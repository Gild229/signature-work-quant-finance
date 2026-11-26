import argparse
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
HANDOFF_PATH = HERE / '173_validate_polymarket_paired_execution_handoff.py'
EXIT_PATH = HERE / '181_rehearse_polymarket_timed_liquidation.py'
HANDOFF = runpy.run_path(str(HANDOFF_PATH))
EXIT = runpy.run_path(str(EXIT_PATH))
BRIDGE, TERM, OBSERVER, ARMS = (HANDOFF[key] for key in ('BRIDGE', 'TERM', 'OBSERVER', 'ARMS'))
CASH, BOOK, FEE, UNIT = (EXIT[key] for key in ('CASH', 'BOOK', 'FEE', 'UNIT'))
ROOT, require, digest, encode = (HANDOFF[key] for key in ('ROOT', 'require', 'DIGEST', 'ENCODE'))
OUTPUT = ROOT / 'polymarket_committed_round_trip_20261126'
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def utc_ns(value):
    require(type(value) is int and value % 1000 == 0, 'fixture_clock_not_exact_in_microseconds')
    return EPOCH + timedelta(microseconds=value // 1000)


def observed_book(context_sha, asset, view, tick):
    levels = {side: tuple((Decimal(price), Decimal(size)) for price, size in view[side]) for side in ('bids', 'asks')}
    require(all(ladder and all(0 < price < 1 and Fraction(price) % tick == 0 and size > 0 for price, size in ladder)
                for ladder in levels.values()), 'displayed_price_or_size_violates_side_tick')
    sources = view['latest_side_sources'].values()
    venue = utc_ns(min(row['market_timestamp_ms'] for row in sources) * 1_000_000)
    receipt = utc_ns(max(row['received_utc_epoch_ns'] for row in sources))
    evidence_id = digest(encode({'context_sha256': context_sha, 'asset_id': asset, 'token_view': view}))
    return BOOK['PAPER']['Book'](asset, venue, receipt, levels['bids'], levels['asks'], evidence_id)


def leg_parameters(roster, at, side, receipt, seals, route, tif):
    require(tif in ('FAK', 'FOK'), 'fixture_requires_marketable_order_type')
    results = {}
    for asset, condition in roster.items():
        request = {'condition_id': condition, 'asset_id': asset, 'exchange_route': route, 'order_side': side,
                   'time_in_force': tif, 'purpose': 'artificial_fixture', 'arrival_at_utc': at.isoformat()}
        result = TERM['preflight_execution_terms'](request, receipt, trusted_admissions=seals)
        require(result['arithmetic_terms_eligible'] and TERM['check_arithmetic'](result['terms']),
                f'{side}_terms_missing_or_incompatible_with_share_arithmetic')
        results[asset] = result
    common = next(iter(results.values()))['terms']
    require(all(row['terms'] == common for row in results.values()), f'{side}_fixture_requires_uniform_terms')
    descriptor, arithmetic = (common[name] for name in ('taker_fee_descriptor', 'taker_fee_arithmetic'))
    fee = FEE['FeeConvention'](rate=Decimal(descriptor['rate']), exponent=descriptor['exponent'], **arithmetic)
    minimum, lot = (CASH['quantity_atoms'](common[name]['amount']) for name in ('minimum_order', 'share_lot'))
    tick = Fraction(common['price_tick']['amount'])
    rules = EXIT['ExitRules'](minimum, lot, tick, tif == 'FAK', fee)
    return rules, {asset: row['receipt_sha256'] for asset, row in results.items()}


def round_trip(journal, expected_journal_sha, packet, submissions, *, scope, method_pins, entry_terms, exit_terms,
               seals, route, buy_tif, sell_tif, capital, order_cap, exit_limits):
    require(type(capital) is int and type(order_cap) is int and 0 < order_cap <= capital, 'invalid_fixture_capital')
    bridge = BRIDGE['bridge'](journal, expected_journal_sha, packet, submissions, **scope)
    actions = HANDOFF['committed_actions'](bridge, submissions, scope['conditions'], method_pins)
    records = list(OBSERVER['load_capture'](journal))
    require(digest(journal.read_bytes()) == expected_journal_sha, 'journal_changed_after_validation')
    clock_offsets = {row['utc_epoch_ns'] - row['monotonic_ns'] for row in records}
    require(len(clock_offsets) == 1, 'fixture_wall_and_receipt_clocks_not_aligned')
    identity = {'session_id': scope['session'], 'event_group': scope['event']}
    markers, arms = BRIDGE['read_commitments'](records, identity)
    for name in ('position_available', 'modeled_exit'):
        matching = [row for row in records if row['kind'] == name]
        require(len(matching) == 1 and matching[0]['payload'] == identity, 'invalid_position_or_exit_marker')
        markers[name] = matching[0]
    finalized = sorted((arm['method_finalized'] for arm in arms.values()), key=lambda row: row['monotonic_ns'])
    chronology = [markers['predictor_cutoff'], *finalized, markers['modeled_arrival'],
                  markers['position_available'], markers['modeled_exit']]
    times = [utc_ns(row['utc_epoch_ns']) for row in chronology]
    stamps = [row['monotonic_ns'] for row in chronology]
    require(all(stamps[i] <= stamps[i + 1] and times[i] <= times[i + 1] for i in range(len(times) - 1))
            and stamps[3] <= stamps[4] < stamps[5] and times[0] < times[1] <= times[2] < times[3] <= times[4] < times[5],
            'fixture_wall_and_receipt_clock_order_disagree')
    cutoff, _, ready, arrival, position_at, exit_at = times
    roster = BRIDGE['asset_roster'](scope['conditions'])
    buy, buy_pins = leg_parameters(roster, arrival, 'buy', entry_terms, seals, route, buy_tif)
    sell, sell_pins = leg_parameters(roster, exit_at, 'sell', exit_terms, seals, route, sell_tif)
    require(set(exit_limits) == roster.keys() and all(isinstance(limit, Fraction) and 0 < limit < 1 and limit % sell.tick == 0
                                                     for limit in exit_limits.values()), 'invalid_exit_price_limits')
    exit_view = BRIDGE['book_view'](journal, scope['session'], roster, stamps[-1], scope['side_age'], scope['silence'])
    require(digest(journal.read_bytes()) == expected_journal_sha, 'journal_changed_during_exit_replay')
    arrival_sha, exit_sha = bridge['modeled_arrival_context_sha256'], exit_view['context_sha256']
    arrival_views = bridge['modeled_arrival_view']['token_views']
    entry_books = {asset: observed_book(arrival_sha, asset, view, buy.tick) for asset, view in arrival_views.items()}
    exit_books = {asset: observed_book(exit_sha, asset, view, sell.tick)
                  for asset, view in exit_view['context']['token_views'].items()
                  if view['status'] == 'qualified_displayed_observation'}
    ledger_terms = {'capital': capital, 'cap': order_cap, 'lot': buy.lot_atoms, 'min_shares': buy.minimum_atoms,
                    'allow_partial': buy.allow_partial, 'tick': buy.tick, 'fee': buy.fee}
    event = BOOK['Event'](scope['event'], BOOK['Clock'](cutoff, ready, arrival, exit_at, exit_at),
                          tuple((condition, tuple(assets)) for condition, assets in scope['conditions'].items()), {}, {})
    accounts = {}
    for arm in ARMS:
        for row in actions[arm]:
            if row['status'] == 'buy_intent':
                HANDOFF['check_ladder_and_size'](row, arrival_views[row['asset_id']], {
                    'price_tick': {'amount': buy.tick}, 'minimum_order': {'amount': Fraction(buy.minimum_atoms, UNIT)},
                    'share_lot': {'amount': Fraction(buy.lot_atoms, UNIT)},
                })
        entry = CASH['account'](event, arm, actions[arm], entry_books, ledger_terms, {}, {})
        fields = ('pUSD_after_entries_atoms', 'executions', 'position_atoms_by_condition')
        position = {key: entry[key] for key in fields}
        position['status'] = 'entry_positions_open' if position['position_atoms_by_condition'] else 'entry_no_positions'
        accounts[arm] = EXIT['exit_account'](position, exit_books, set(exit_books) == roster.keys(), exit_limits, sell, capital)
    difference = None
    if all(account['fully_liquidated_net_return'] is not None for account in accounts.values()):
        agent_cash, kalman_cash = (accounts[arm]['pUSD_cash_after_modeled_exits_atoms'] for arm in ARMS)
        difference = FEE['fraction_record'](Fraction(agent_cash - kalman_cash, capital))
    policy = {'route': route, 'buy_tif': buy_tif, 'sell_tif': sell_tif, 'starting_capital_atoms': capital,
              'per_order_cap_atoms': order_cap, 'sell_limits': {asset: str(price) for asset, price in exit_limits.items()},
              'receipt_clock_schedule_ns': scope['times'], 'max_side_age_ns': scope['side_age'],
              'max_inbound_silence_ns': scope['silence']}
    return {'session_id': scope['session'], 'event_group': scope['event'], 'journal_sha256': expected_journal_sha,
            'input_sha256': bridge['bindings']['predictor_sha256'], 'artificial_policy': policy,
            'artificial_policy_sha256': digest(encode(policy)),
            'committed_arms': bridge['arms'], 'actions_used': actions, 'arrival_context_sha256': arrival_sha,
            'exit_context_sha256': exit_sha, 'entry_term_receipt_sha256_by_asset': buy_pins,
            'exit_term_receipt_sha256_by_asset': sell_pins, 'latest_model_ready_at_fixture_utc': ready.isoformat(),
            'modeled_entry_at_fixture_utc': arrival.isoformat(), 'modeled_position_at_fixture_utc': position_at.isoformat(),
            'modeled_exit_at_fixture_utc': exit_at.isoformat(), 'accounts': accounts,
            'artificial_agent_minus_kalman_fully_liquidated_return': difference}


def fixtures(folder):
    condition = BRIDGE['CONDITION']
    conditions, session, event = (BRIDGE[key] for key in ('CONDITIONS', 'SESSION', 'EVENT'))
    yes, no = conditions[condition]
    identity = {'session_id': session, 'event_group': event}
    millis = 1_000_000
    times = {key: value * millis for key, value in BRIDGE['TIMES'].items()}
    clock_origin = 946_684_800_000_000_000
    journal = folder / 'fixture_journal.jsonl'
    history = [(10, 'started', {'schema': OBSERVER['SCHEMA'], 'session_id': session,
                                'roster': BRIDGE['asset_roster'](conditions), 'heartbeat_seconds': 1}),
               (20, 'connected', None), (30, 'subscribed', '{}')]

    def save(records, clock_shift_at=None):
        previous = OBSERVER['HASH_ZERO']
        encoded = []
        for i, (ms, kind, payload) in enumerate(sorted([*history, *records, (170, 'terminated', {})])):
            record = {'local_sequence': i, 'utc_epoch_ns': clock_origin + ms * millis, 'monotonic_ns': ms * millis,
                      'kind': kind, 'payload': payload, 'previous_sha256': previous}
            if ms == clock_shift_at:
                record['utc_epoch_ns'] += 30 * millis
            previous = digest(BRIDGE['canonical'](record))
            encoded.append(BRIDGE['canonical'](record | {'sha256': previous}) + b'\n')
        journal.write_bytes(b''.join(encoded))
        return digest(journal.read_bytes())

    def snapshot(ms, ask, bid):
        rows = [{'event_type': 'book', 'asset_id': asset, 'market': condition, 'timestamp': str(clock_origin // millis + ms - 1),
                 'bids': [{'price': bid, 'size': '5'}], 'asks': [{'price': ask, 'size': '5'}]} for asset in (yes, no)]
        return ms, 'received_text', OBSERVER['canonical'](rows)

    def terms(side, rate, until='2000-01-01T00:00:01+00:00'):
        _, receipt = TERM['fixture']()
        record = receipt['records'][0]
        record['order_side'] = side
        record['terms']['taker_fee_descriptor']['value']['rate'] = rate
        for item in record['terms'].values():
            item['source'].update(available_at_utc='1999-12-31T23:59:59+00:00', effective_from_utc='2000-01-01T00:00:00+00:00',
                                  effective_until_utc=until)
        receipt['records'] = [deepcopy(record) | {'condition_id': condition, 'asset_id': asset} for asset in (yes, no)]
        return encode(receipt)

    base = [snapshot(40, '0.65', '0.25'), (50, 'predictor_cutoff', identity), snapshot(85, '0.40', '0.25'),
            (100, 'modeled_arrival', identity), (105, 'position_available', identity), (150, 'modeled_exit', identity)]
    save(base)
    scope = {'session': session, 'event': event, 'conditions': conditions, 'times': times, 'side_age': 32 * millis,
             'silence': 35 * millis}
    packet = BRIDGE['canonical']({'schema': 'artificial_shared_market_packet_v1', 'scope': BRIDGE['SCOPE'], **identity,
                                  'exclusive_cutoff_monotonic_ns': times['cutoff'], 'conditions': conditions})
    view = BRIDGE['book_view'](journal, session, BRIDGE['asset_roster'](conditions), times['cutoff'], scope['side_age'], scope['silence'])
    bindings = BRIDGE['prediction_input'](packet, view, session, event, conditions, times['cutoff'])
    submissions = BRIDGE['fixture_submissions'](identity, bindings)
    request, response = submissions['agent']
    response = json.loads(response)
    response['condition_actions'][0].update(status='buy_intent', asset_id=yes, requested_shares='2', limit_price='0.55')
    submissions['agent'] = (request, encode(response))
    pins = {arm: json.loads(raw[0])['method_manifest_sha256'] for arm, raw in submissions.items()}
    entry_terms, exit_terms = terms('buy', '0.01'), terms('sell', '0.02')

    def run(extra, *, replies=None, late=90, sell_receipt=exit_terms, event_scope=scope, clock_shift_at=None,
            capital=2 * UNIT):
        markers = []
        for arm, start, end in (('agent', 60, 75), ('kalman', 61, late)):
            asked, finalized = map(digest, submissions[arm])
            marker = identity | {'arm': arm, 'request_sha256': asked}
            markers.extend(((start, 'method_request', marker), (end, 'method_finalized', marker | {'response_sha256': finalized})))
        anchor = save([*base, *markers, *extra], clock_shift_at)
        seals = {digest(raw): {'issuer': 'artificial reviewer', 'purpose': 'artificial_fixture'} for raw in (entry_terms, sell_receipt)}
        return round_trip(journal, anchor, packet, replies or submissions, scope=event_scope, method_pins=pins,
                          entry_terms=entry_terms, exit_terms=sell_receipt, seals=seals, route='artificial.route',
                          buy_tif='FAK', sell_tif='FAK', capital=capital, order_cap=UNIT,
                          exit_limits={asset: Fraction('0.48') for asset in (yes, no)})

    def rejects(reason, **kwargs):
        try:
            run([snapshot(140, '0.75', '0.55')], **kwargs)
        except ValueError as error:
            require(str(error) == reason, f'unexpected_fixture_rejection: {error}')
            return True
        raise AssertionError(f'unrejected_fixture_change: {reason}')

    exact = run([snapshot(140, '0.75', '0.55')])
    tied = run([snapshot(150, '0.75', '0.55')])
    equal_price_new_record = run([snapshot(139, '0.75', '0.55')])
    larger_account = run([snapshot(140, '0.75', '0.55')], capital=3 * UNIT)
    response['condition_actions'][0]['requested_shares'] = '3'
    changed = submissions | {'agent': (request, encode(response))}
    result_key = 'artificial_agent_minus_kalman_fully_liquidated_return'
    account = exact['accounts']['agent']
    checks = {
        'committed_amount_reaches_buy_ledger': account['entry']['executions'][condition]['filled_atoms'] == 2 * UNIT,
        'exit_uses_separately_admitted_fee': account['exits'][yes]['fee_atoms'] == 9_900,
        'integer_cash_reconciles_both_legs': account['pUSD_cash_after_modeled_exits_atoms'] == 2_285_300
            and exact[result_key] == FEE['fraction_record'](Fraction(285_300, 2 * UNIT)),
        'entry_does_not_substitute_for_missing_exit': tied[result_key] is None
            and tied['accounts']['agent']['residual_share_atoms'] == {yes: 2 * UNIT},
        'equal_price_new_book_has_distinct_lineage': equal_price_new_record[result_key] == exact[result_key]
            and equal_price_new_record['exit_context_sha256'] != exact['exit_context_sha256']
            and equal_price_new_record['accounts']['agent']['exits'][yes]['book_evidence_id'] != account['exits'][yes]['book_evidence_id'],
        'capital_change_has_distinct_policy_digest': larger_account['journal_sha256'] == exact['journal_sha256']
            and larger_account['artificial_policy_sha256'] != exact['artificial_policy_sha256']
            and larger_account[result_key] == FEE['fraction_record'](Fraction(285_300, 3 * UNIT)),
        'changed_quantity_rejected': rejects('committed_artifact_digest_mismatch', replies=changed),
        'late_model_rejected': rejects('request_or_finalization_outside_shared_clock', late=96),
        'shifted_quote_wall_clock_rejected': rejects('fixture_wall_and_receipt_clocks_not_aligned', clock_shift_at=85),
        'wrong_event_rejected': rejects('marker_session_or_event_mismatch', event_scope=scope | {'event': 'different_fixture_event'}),
        'buy_terms_cannot_price_the_sale': rejects('sell_terms_missing_or_incompatible_with_share_arithmetic', sell_receipt=entry_terms),
        'expired_exit_terms_rejected': rejects('sell_terms_missing_or_incompatible_with_share_arithmetic',
                                               sell_receipt=terms('sell', '0.02', '2000-01-01T00:00:00.150000+00:00')),
    }
    require(all(checks.values()), f'failed_checks: {[key for key, value in checks.items() if not value]}')
    return {'scope': 'artificial_fixture_only', 'checks': checks, 'complete_example': exact, 'missing_exit_example': tied}


def run(output, verify):
    name = 'artificial_committed_round_trip.json'
    with TemporaryDirectory(prefix='sw-committed-round-trip-', dir=output.parent) as folder:
        stage = Path(folder)
        examples = fixtures(stage)
        body = encode(examples)
        clock_source = BRIDGE['ACTION']['CLOCK']
        payout = CASH['PAYOUT']
        paths = {Path(__file__).resolve(), HANDOFF_PATH, EXIT_PATH, HANDOFF['BRIDGE_PATH'], HANDOFF['TERM_PATH'],
                 BRIDGE['BOOK_PATH'], BRIDGE['ACTION_PATH'], BRIDGE['BOOK']['OBSERVER_SOURCE'], EXIT['CASH_PATH'],
                 BRIDGE['ACTION']['CLOCK_PATH'], clock_source['INTAKE_PATH'], clock_source['INTAKE']['BOOK_CODE'],
                 CASH['FEE']['DECODER_PATH'], payout['POSITION_RUNNER'], payout['POSITION']['HELPER_PATH'],
                 payout['POSITION']['CHAIN_PATH'],
                 *CASH['SOURCES'].values(), *BOOK['LIBRARIES'].values()}
        sources = {str(path): digest(path.read_bytes()) for path in paths}
        payload = {'state': 'artificial_round_trip_bound_to_recorder_commitments', 'checks': examples['checks'],
                   'source_code_sha256': sources, 'files_sha256': {name: digest(body)}, 'market_rows_read': 0,
                   'inference_calls': 0, 'network_requests': 0, 'formal_scoring_runs': 0, 'orders_sent': 0,
                   'formal_protocol_selected': False,
                   'limits': ['Artificial single-recorder input, terms, fees, dates and positions only.',
                              'The fixture uses the same modelled capital and separately admitted uniform terms for both methods.',
                              'No historical or prospective execution eligibility or actual fill is inferred.']}
        if verify:
            receipt = json.loads((output / 'completion.json').read_bytes())
            require((output / name).read_bytes() == body and receipt == payload | {'recorded_at_utc': receipt['recorded_at_utc']},
                    'round_trip_receipt_or_reproduction_differs')
            return receipt
        require(not output.exists(), 'output_already_exists')
        receipt = payload | {'recorded_at_utc': datetime.now(UTC).isoformat()}
        published = stage / output.name
        published.mkdir()
        (published / name).write_bytes(body)
        (published / 'completion.json').write_bytes(encode(receipt))
        published.rename(output)
        return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    print(json.dumps(run(args.output, args.verify), sort_keys=True, indent=2))
