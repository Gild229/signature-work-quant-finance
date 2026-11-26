import ast
import csv
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path


PROJECT = Path('/Users/lyc1z/Documents/ChatGPT/SW')
EVIDENCE = PROJECT / 'evidence/restart_20261009'
PROPOSAL = Path('/Users/lyc1z/Desktop/SWMentorandProjectProposalChangeFormClassof2027_Submission_1475402881.pdf')
ORIGINAL = PROJECT / 'evidence/local_snapshot/kalman_price_volume_model.py'
ADAPTER = PROJECT / 'src/user_model_adapter.py'
SOURCE_SHA = '72b9d60db5832ff0cf57ab5dbdd22304d4eb4b0a63a3fb1d98c7630ea4523504'
OUTPUT = EVIDENCE / 'polymarket_proposal_input_compatibility_20261126'
SHARED = EVIDENCE / 'polymarket_nov21_24_shared_development_events_20261126'
TRANSPORT = EVIDENCE / 'polymarket_nov21_24_shared_market_transport_20261126'
MATCHED = EVIDENCE / 'polymarket_nov21_24_matched_kalman_input_preflight_20261126'
DAILY = EVIDENCE / 'btc_history_20261108'
DAILY_FEATURES = EVIDENCE / 'btc_history_features_20261108'
SETTLEMENT_CLOCK = EVIDENCE / 'polymarket_later_settlement_key_candidates_20261126'
EARLIER_SPOT = EVIDENCE / 'polymarket_spot_candidate_20261125'
BINDINGS = {}


def require(predicate, reason):
    if not predicate:
        raise ValueError(reason)


def checked(path, expected=None):
    body = path.read_bytes()
    actual = sha256(body).hexdigest()
    require(expected is None or actual == expected, f'Unexpected source digest: {path}')
    BINDINGS[str(path)] = actual
    return body


def read_json(path, expected=None):
    return json.loads(checked(path, expected))


def retained(directory, manifest, name):
    return read_json(directory / name, manifest['files_sha256'][name])


def source_dependencies():
    checked(PROPOSAL, SOURCE_SHA)
    matched = read_json(MATCHED / 'completion.json')
    pins = retained(MATCHED, matched, 'kernel_and_feature_order_pins.json')
    checked(ORIGINAL, pins['original_snapshot_sha256'])
    tree = ast.parse(checked(ADAPTER))
    define = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'build_user_features')
    fields = next(ast.literal_eval(node.value) for node in define.body if isinstance(node, ast.Assign)
                  and [target.id for target in node.targets if isinstance(target, ast.Name)] == ['required'])
    require(set(fields) == {'symbol', 'date', 'open', 'high', 'low', 'close', 'LC', 'volume', 'amount',
                            'C_limit', 'K_limit', 'sp_limit'}, 'Authentic adapter field requirements changed')
    return {'proposal_sha256': SOURCE_SHA, 'proposal_pages_reviewed': [2, 3, 4],
            'authentic_adapter_required_fields': fields,
            'source_factor_order_pins_verified': len(pins['source_feature_order_pins']),
            'authentic_source_run': False}


def polymarket_contract():
    shared = read_json(SHARED / 'completion.json')
    transport = read_json(TRANSPORT / 'completion.json')
    events = retained(SHARED, shared, 'event_index.json')['events']
    encoded = retained(TRANSPORT, transport, 'transport_and_capacity_by_event.json')
    tokens, conditions, rows, events_out = set(), set(), 0, []
    observation_fields = {'archive_file', 'asset_id', 'condition_id', 'hour_utc', 'manifest_generation',
                          'received_at_utc', 'recv_lag_ms', 'reported_side', 'reported_token_price',
                          'reported_token_size', 'row_ordinal', 'strike_usdt', 'token_side',
                          'transaction_hash', 'venue_at_utc'}
    transport_fields = ['condition_index', 'received_offset_ms', 'reported_receive_lag_ms', 'token_index',
                        'reported_token_price', 'reported_token_size', 'reported_side']
    require(shared['development_only'] and not shared['outcome_fields_read'] and not transport['settlement_outcomes_read'],
            'Source is outside the retained development-only information scope')
    for event, view in zip(events, encoded, strict=True):
        packet = read_json(Path(event['packet_path']), event['packet_sha256'])
        compact = read_json(Path(view['transport_path']), view['transport_sha256'])
        counts = len(packet['observations'])
        require(view['source_packet_sha256'] == event['packet_sha256'] and
                event['event_date_et'] == packet['event_date_et'] == compact['event_date_et'] == view['event_date_et'] and
                packet['conditions'] == compact['conditions'] and len(packet['conditions']) == 11 and
                counts == len(compact['trade_rows']) == view['trade_observations'] == event['observed_trade_rows'] and
                compact['trade_columns'] == transport_fields and
                all(set(row) == observation_fields for row in packet['observations']), 'Shared packet schema or ancestry changed')
        end = datetime.fromisoformat(packet['decision_time_utc'])
        start = datetime.fromisoformat(packet['start_inclusive_utc'])
        require(end - start == timedelta(hours=6) and end.utcoffset() == start.utcoffset() == timedelta(0),
                'Changed shared observation window')
        for row in packet['conditions']:
            require(set(row) == {'condition_id', 'no_asset_id', 'yes_asset_id', 'strike_usdt'} and
                    row['condition_id'] not in conditions and row['yes_asset_id'] != row['no_asset_id'] and
                    not {row['yes_asset_id'], row['no_asset_id']} & tokens, 'Shared instrument identities are not independent keys')
            conditions.add(row['condition_id'])
            tokens.update((row['yes_asset_id'], row['no_asset_id']))
        rows += counts
        events_out.append({'event_date_et': event['event_date_et'], 'start_utc': start.isoformat(),
                           'cutoff_utc_exclusive': end.isoformat(), 'retained_trade_observations': counts})
    require(rows == transport['observations_roundtrip_verified'] == 5744 and len(conditions) == 44 and len(tokens) == 88,
            'Stored development cohort coverage changed')
    return {'events': events_out, 'distinct_conditions': len(conditions), 'distinct_tokens': len(tokens),
            'fill_rows': rows, 'source_observation_fields': sorted(observation_fields),
            'transport_fields': transport_fields, 'binance_spot_values_in_shared_packets': False,
            'precutoff_order_book_in_shared_packets': False}


def spot_contract(polymarket):
    daily = read_json(DAILY / 'completion.json')
    path, = (Path(path) for path in daily['file_sha256'] if str(path).endswith('.csv'))
    bars = daily['period']
    body = checked(path, daily['file_sha256'][str(path)]).decode()
    reader = csv.DictReader(body.splitlines())
    first = date.fromisoformat(bars['start'])
    last = date.fromisoformat(bars['end'])
    dates = [date.fromisoformat(row['date']) for row in reader]
    require(dates == [first + timedelta(days=i) for i in range((last - first).days + 1)] and
            len(dates) == bars['daily_rows'] and {'open', 'high', 'low', 'close', 'volume_btc',
                                                 'quote_volume_usdt', 'trade_count'} <= set(reader.fieldnames),
            'Retained BTC daily schema or continuity changed')
    overlap = set(dates) & {datetime.fromisoformat(event['cutoff_utc_exclusive']).date() for event in polymarket['events']}
    require(not overlap, 'A new contemporaneous daily data range requires review')
    feature_path = DAILY_FEATURES / 'BTCUSDT-1d-2018-01_2026-10-features.json'
    features = read_json(feature_path)
    require(features['clean_sha256'] == daily['file_sha256'][str(path)] and
            features['label_column'] == 'label_next_oc', 'Development feature metadata does not bind the spot source')
    earlier = read_json(EARLIER_SPOT / 'completion.json')
    later = read_json(SETTLEMENT_CLOCK / 'completion.json')
    require(not earlier['point_in_time_availability_verified'] and not later['actual_candle_prices_read'] and
            set(later['requested_event_dates_et']) == {event['event_date_et'] for event in polymarket['events']},
            'Other retained Binance evidence changed its timing or value scope')
    return {'daily_period': bars, 'daily_fields': reader.fieldnames, 'event_days_with_same_day_retained_daily_bars': 0,
            'daily_store_continues_through_event_cohort': False,
            'older_spot_minute_candidate_windows': earlier['counts']['windows'],
            'later_settlement_candidate_candle_keys_only': later['candidate_clock_rows'],
            'development_feature_count': len(features['feature_columns']),
            'development_response': 'next_utc_day_spot_open_to_close', 'actual_market_publication_clock_verified': False}


def compatibility_classes():
    return [
        ['adjusted_relative_daily_candles',
         'Stock OHLC with an adjustment-aware prior close and one continuing security.',
         'Raw OHLC and observed prior UTC close support comparable algebra. Stock adjustment-aware LC and exchange sessions are absent.',
         'Native token premiums and strikes are not underlying daily OHLC or prior close. Fill-derived candles require new bar and coverage semantics.'],
        ['volume_and_turnover_shocks',
         'Daily same-asset base quantity and quote trading value, with rolling baselines.',
         'BTC quantity and USDT turnover support equivalent relative transformations with currency and window review.',
         'Reported outcome-token size and premium imply contract activity, not BTC base quantity or spot trading amount.'],
        ['momentum_volatility_and_technical_inputs',
         'Comparable ordered close and OHLC histories for the same security, including sufficient warm-up.',
         'Persistent spot pair supplies daily observations. Calendar-day horizons and exact formulas need review.',
         'Only six hours per distinct contract-day and irregular prints. Local activity statistics would be new features.'],
        ['hurst_and_variance_ratio_style_persistence',
         'Sufficient comparable returns at a defined regular interval for one continuing process.',
         'Daily BTC history supplies a candidate regular series. Horizons and estimator choices remain subject to review.',
         'Four separate short windows and distinct expiring claims do not supply an unchanged daily series.'],
        ['liquidity_proxies',
         'Realized trading value for amount-based proxies. Costs or displayed liquidity additionally need execution observations.',
         'Trading value supports amount-based transforms, independently of actual cost and fill evidence.',
         'Contract trade activity and separately retained book points serve different roles. The shared pre-cutoff packet has no order book.'],
        ['cross_asset_market_state_beta_relative_strength_and_ranking',
         'A defined independent market series or contemporaneous multi-security panel and valid comparison universe.',
         'One BTCUSDT pair cannot reproduce stock breadth, ranking or an independently benchmarked beta.',
         'Threshold conditions share one underlying event. Strike ordering is not the original stock comparison universe.'],
        ['cross_inputs_execution_and_risk',
         'Each parent feature for interactions plus appropriate security-specific execution and risk inputs.',
         'Only interactions whose ingredients transfer can be considered. Stock trading-limit inputs and cost model are absent.',
         'New domain interactions and settlement, order action and costs need a reviewed contract spec. Packet returns do not exist.'],
    ]


def main():
    source = source_dependencies()
    polymarket = polymarket_contract()
    spot = spot_contract(polymarket)
    matrix = {'columns': ['proposal_feature_class', 'original_required_information',
                          'retained_binance_dailies', 'retained_polymarket_trade_packet'],
              'classification_rows': compatibility_classes(), 'source': source,
              'polymarket': polymarket, 'binance_spot': spot,
              'literal_full_adapter_compatible_with_either_input': False,
              'decision_status': None,
              'student_review_needed': [
                  'Specify whether to preserve daily spot price-volume inputs as a separately receipt-bounded shared covariate or define an explicit contract-native adaptation.',
                  'If using spot covariates, specify closed-bar receipt cutoff, market calendar, common data access and permitted transformations for both comparison arms.',
                  'If using contract-native observations, specify series identity, bar or event-time definitions, zero-trade handling and availability of each approved input.',
                  'Document dropped or redefined source blocks, choose response and action mapping, and keep the matched fixed and online inputs identical.',
              ]}
    OUTPUT.mkdir(exist_ok=False)
    target = OUTPUT / 'feature_input_compatibility.json'
    target.write_text(json.dumps(matrix, indent=2) + '\n')
    receipt = {'status': 'offline_proposal_feature_input_compatibility_verified',
               'recorded_at_utc': datetime.now(UTC).isoformat(),
               'runner': str(Path(__file__).resolve()),
               'runner_sha256': sha256(Path(__file__).read_bytes()).hexdigest(),
               'input_sha256': BINDINGS, 'matrix_sha256': sha256(target.read_bytes()).hexdigest(),
               'proposal_feature_classes_audited': len(matrix['classification_rows']),
               'polymarket_development_events': len(polymarket['events']),
               'polymarket_development_conditions': polymarket['distinct_conditions'],
               'polymarket_development_fill_schema_rows_checked': polymarket['fill_rows'],
               'verified_matching_spot_covariate_packets_at_event_cutoffs': 0,
               'private_market_data_read': False, 'private_formulas_published': False,
               'features_calculated': 0, 'fits_or_forecasts': 0, 'outcomes_read': False, 'network_calls': 0,
               'formal_protocol_selected': False}
    (OUTPUT / 'completion.json').write_text(json.dumps(receipt, indent=2) + '\n')
    print(json.dumps({key: value for key, value in receipt.items() if key != 'input_sha256'}, indent=2))


if __name__ == '__main__':
    main()
