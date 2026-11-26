from collections import Counter
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import subprocess
from tempfile import TemporaryDirectory
from time import sleep
from urllib.parse import urlsplit

import pyarrow as pa


HERE = Path(__file__).resolve().parent
HELPER_PATH = HERE / '63_audit_polymarket_nov20_book_witnesses.py'
TRADE_PATH = HERE / '67_audit_polymarket_post_fee_taker_sample.py'
HELPER = runpy.run_path(str(HELPER_PATH))
ROOT = HELPER['ROOT']
OUTPUT = ROOT / 'polymarket_nov21_24_native_fee_field_20261126'
POINTS = ROOT / 'polymarket_nov21_24_execution_parameter_admission_20261126'
EARLIER = ROOT / 'polymarket_nov21_23_precutoff_trade_inputs_20261126'
LATER = ROOT / 'polymarket_post_fee_taker_sample_20261126'
WITNESS = ROOT / 'polymarket_nov24_fee_book_witness_20261126'
CATALOG = ROOT / 'polymarket_nov21_25_v31_manifest_20261126'
COLUMNS = ('event_type', 'market', 'asset_id', 'timestamp', 'recv_lag_ms', 'row_ordinal', 'transaction_hash', 'fee_rate_bps')
EXPECTED_DATE_COUNTS = {'2026-11-21': 1, '2026-11-22': 1, '2026-11-23': 1, '2026-11-24': 3}
SOURCE_REVISION = 'ccc0596074f4dfd62c944fbca4de252893b82b4b'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(raw):
    return sha256(raw).hexdigest()


def bound(directory, filename, digests):
    receipt = directory / 'completion.json'
    path = directory / filename
    manifest_bytes, content = receipt.read_bytes(), path.read_bytes()
    manifest = json.loads(manifest_bytes)
    require(digest(content) == manifest['files_sha256'][filename], f'Stored evidence digest changed: {path.name}')
    digests.update({str(receipt): digest(manifest_bytes), str(path): digest(content)})
    return manifest, ([json.loads(line) for line in content.splitlines()] if path.suffix == '.jsonl' else json.loads(content))


def utc(value):
    stamp = datetime.fromisoformat(value)
    require(stamp.utcoffset() == timedelta(0), 'Expected UTC timestamp')
    return stamp.astimezone(UTC)


def same_trade(row, target):
    market, asset, tx = row['market'], row['asset_id'], row['transaction_hash']
    venue, lag, ordinal = row['timestamp'], row['recv_lag_ms'], row['row_ordinal']
    return (row['event_type'] == 'last_trade_price' and market == bytes.fromhex(target['condition_id'][2:])
            and asset == int(target['asset_id']).to_bytes(32, 'big') and tx == bytes.fromhex(target['transaction_hash'][2:])
            and venue == utc(target['archive_venue_at_utc']) and type(lag) is int and lag >= 0
            and venue + timedelta(milliseconds=lag) == utc(target['archive_received_at_utc'])
            and type(ordinal) is int and ordinal >= 0 and target.get('row_ordinal', ordinal) == ordinal)


def read_plans(digests):
    prior, points = bound(POINTS, 'observed_parameter_points.json', digests)
    _, conditions = bound(POINTS, 'condition_parameter_status.json', digests)
    archive_report, parts = bound(EARLIER, 'part_receipts.json', digests)
    late_report, selection = bound(LATER, 'selected_transactions.json', digests)
    witness_receipt, witness = bound(WITNESS, 'fee_book_witness_pair.json', digests)
    _, manifests = bound(CATALOG, 'date_coverage.jsonl', digests)
    retained = points['observed_fee_points']
    require(prior['conditions'] == len(conditions) == 44 and prior['quote_coordinates_with_admissible_execution_parameters'] == 0
            and not prior['settlement_outcomes_read'] and Counter(row['event_date_et'] for row in retained) == EXPECTED_DATE_COUNTS
            and len({row['transaction_hash'] for row in retained}) == 6, 'Unexpected prior fee scope')
    require(archive_report['status'] == 'completed', 'Incomplete pinned earlier trade projection')
    dependencies = {**witness_receipt['dependency_sha256'], str(TRADE_PATH): late_report['runner_sha256']}
    for name, expected in dependencies.items():
        require(digest(Path(name).read_bytes()) == expected, 'A prior range reader dependency changed')
        digests[name] = expected
    known = {(row['event_date_et'], row['condition_id']): {row['yes_asset_id'], row['no_asset_id']} for row in conditions}
    require(all(row['asset_id'] in known[row['event_date_et'], row['condition_id']] for row in retained),
            'Existing actual fee point outside exact roster')
    date = '2026-11-24'
    older_plans = []
    for row in retained:
        lineage = row['archived_print_identity_from_83']
        if lineage is None:
            require(row['event_date_et'] == date, 'Unexpected missing source ordinal')
            continue
        part, = (candidate for candidate in parts if candidate['file'] == lineage['archive_file'])
        require(part['manifest_generation'] == lineage['manifest_generation'] and part['state'] == 'verified_projection',
                'Bound earlier archive part changed')
        older_plans.append({'event_date_et': row['event_date_et'], 'url': part['archive_url'],
                            'manifest_generation': part['manifest_generation'], 'manifest_sha256': part['manifest_sha256'],
                            'object_identity': part['object_identity'], 'groups': part['trade_groups_read'],
                            'targets': [{**row, 'row_ordinal': lineage['row_ordinal']}]})
    selected, = (item for item in selection if item['target']['event_date_et'] == date)
    manifest, = (item for item in manifests if item['event_date_et'] == date)
    require(selected['manifest_sha256'] == manifest['manifest_sha256'], 'Late selected trade generation mismatch')
    late_targets = []
    for row in retained:
        if row['event_date_et'] != date:
            continue
        source, = (item for item in selected['sample'] if item['transaction_hash'] == row['transaction_hash'])
        require(source['archive_rows_for_transaction'] == 1 and not source['conflicting_archive_token_identity']
                and source['condition_id'] == row['condition_id'] and source['asset_id'] == row['asset_id']
                and utc(source['collector_received_at_utc']) == utc(row['archive_received_at_utc'])
                and utc(source['venue_at_utc']) == utc(row['archive_venue_at_utc']), 'Late sampled transaction clocks differ')
        if row['transaction_hash'] == witness['point']['transaction_hash']:
            row = {**row, 'row_ordinal': witness['records']['last_trade_price']['row_ordinal']}
        late_targets.append(row)
    require(len(late_targets) == 3 and len(selected['parts']) == 2, 'Late published files differ from bounded two-part scope')
    ordered_parts = sorted(selected['parts'], key=lambda itm: '.crypto.bitcoin.parquet' not in itm['url'])
    later_plans = [{'event_date_et': date, 'url': part['url'], 'manifest_generation': manifest['manifest_generation'],
                    'manifest_sha256': manifest['manifest_sha256'], 'object_identity': part['object_identity'],
                    'groups': part['trade_row_groups'], 'targets': late_targets} for part in ordered_parts]
    return older_plans, later_plans, len(conditions)


def select_groups(metadata, plan):
    wanted = plan['groups']
    require(wanted and len(wanted) <= 2, 'Trade-only projection groups exceed point scan scope')
    for group_number in wanted:
        group = metadata.row_group(group_number)
        columns = {group.column(i).path_in_schema: group.column(i) for i in range(group.num_columns)}
        event = columns['event_type'].statistics
        require(event is not None and event.has_min_max and event.min == event.max == 'last_trade_price',
                'A previously sealed group includes non-trade rows')
    return wanted


def scan(plan, reader):
    url, identity = plan['url'], plan['object_identity']
    date = plan['event_date_et']
    parsed = urlsplit(url)
    part = parsed.path.rsplit('/', 1)[-1]
    hour = '11' if date == '2026-11-24' else '05'
    require(parsed.scheme == 'https' and parsed.netloc == 'dl.pendulumflow.com' and not parsed.query and not parsed.fragment
            and parsed.path.startswith(f'/v3.1/{date}/{hour}/')
            and part in (f'{date}T{hour}.crypto.parquet', f'{date}T{hour}.crypto.bitcoin.parquet'),
            'Read outside the previously permitted archive parts')
    observed = HELPER['SOURCE']['archive_head'](url, {'size': int(identity['content-length']), 'sha256': identity['x-bz-info-sha256']})
    require(observed == identity, 'Original archive object changed')
    table, _ = HELPER['projection'](reader, part, url, identity, COLUMNS, lambda metadata: select_groups(metadata, plan))
    rows = table.to_pylist()
    known = []
    for target in plan['targets']:
        matches = [row for row in rows if same_trade(row, target)]
        require(len(matches) <= 1, 'The exact clock/transaction identity has duplicate archive rows')
        if not matches:
            continue
        match, = matches
        bps = match['fee_rate_bps']
        require(bps is None or (type(bps) is int and 0 <= bps < 65536), 'Unexpected native archive field type')
        known.append({key: target[key] for key in ('event_date_et', 'condition_id', 'asset_id', 'transaction_hash',
                                                    'archive_received_at_utc', 'archive_venue_at_utc', 'chain_inclusion_time_utc',
                                                    'fee_collateral_atoms_observed', 'fee_collateral_decimals',
                                                    'aggregate_cash_transfer_verified')}
                     | {'source_archive_file': part, 'manifest_generation': plan['manifest_generation'],
                        'archive_row_ordinal': match['row_ordinal'], 'native_fee_rate_bps': bps,
                        'native_fee_field_status': 'missing' if bps is None else 'observed',
                        'identifies_historical_market_tariff_or_rounding': False})
    return known


def cap_explainer():
    base = f'https://github.com/Polymarket/ctf-exchange-v2/blob/{SOURCE_REVISION}/src/exchange'
    return {'exchange_repository_revision': SOURCE_REVISION,
            'contract_entrypoint': f'{base}/CTFExchange.sol', 'fees_guard': f'{base}/mixins/Fees.sol',
            'trading_guard_context': f'{base}/mixins/Trading.sol', 'signed_order_struct': f'{base}/libraries/Structs.sol',
            'official_migration_guide': 'https://docs.polymarket.com/v2-migration#fee-model',
            'official_order_constraints': 'https://docs.polymarket.com/trading/place-orders',
            'official_market_channel': 'https://docs.polymarket.com/api-reference/wss/market',
            'official_fee_epoch': 'https://docs.polymarket.com/changelog/predictions#defi-fee-and-rebate-changes',
            'archive_field_and_schema': 'https://archive.pendulumflow.com/formats/v3.1#columns',
            'fee_execution_amount_supplied_by_operator_at_match': True,
            'fee_rate_present_in_v2_signed_order_struct': False,
            'fee_cap_units_and_formula': 'For nonzero cap and fee, bounded by floor(gross trade collateral atoms times maxFeeRateBps / 10000). Cap 0 disables the guard.',
            'exchange_cap_as_of_scope_queried': False,
            'contract_api_identifies_per_condition_fee_curve_or_rounding': False,
            'public_clob_order_validation': 'Current REST order book or market metadata exposes min and tick. The documented client checks apply to the submitted order, not to displayed residual quantities or partial fills.',
            'native_new_market_initial_tick': 'Wire event may carry order_price_min_tick_size. Provider posted lean schema does not retain that field or a historical min-order or fee configuration. A tick transition is not evidence of an uninterrupted active interval.',
            'optional_application_boundary': {
                'retained_displayed_levels_and_sizes': 'No order admission, fee parameter, or market minimum is needed to describe displayed levels. Returns and fill claims remain out of scope.',
                'passive_only_order_policy': 'Official dated maker platform fee is zero. This would still require a chosen maker policy, dated order admissibility, queue and fill evidence. Rebates are separate and are not asserted.',
                'resolve_and_redeem_without_clob_exit': 'Exit-side CLOB tick, minimum and taker fee are inapplicable to redemption itself. Entry terms, resolution/credit evidence and timing are separate.',
            }}


def main():
    if OUTPUT.exists():
        raise FileExistsError(OUTPUT)
    digests = {}
    early, late, conditions = read_plans(digests)
    captured, requests = [], []
    halt = False
    for plan in early + late:
        used = {row['transaction_hash'] for row in captured}
        targets = [row for row in plan['targets'] if row['transaction_hash'] not in used]
        item = {key: plan[key] for key in ('event_date_et', 'url', 'object_identity', 'manifest_generation', 'manifest_sha256', 'groups')}
        if not targets or halt:
            requests.append({**item, 'status': 'not_needed_exact_matches_already_bound' if not targets else 'left_unverified_after_remote_access_rejection', 'range_reads': []})
            continue
        reader = HELPER['BoundedRanges']()
        try:
            observed = scan({**plan, 'targets': targets}, reader)
            captured.extend(observed)
            item.update(status='exact_projection_verified', exact_known_rows_reconciled=len(observed))
        except (KeyError, ValueError, OSError, subprocess.SubprocessError, pa.ArrowException) as exc:
            stderr = getattr(exc, 'stderr', None)
            failure = stderr.decode(errors='replace').strip() if isinstance(stderr, bytes) else str(exc)
            halt = bool(re.search(r'\b(?:HTTP|error|status)\D{0,18}(?:401|403|429)\b', failure, re.I))
            item.update(status='provider_or_projection_unverified', reason=failure[:450])
        item.update(range_reads=reader.reads, range_bytes_requested=reader.bytes_requested)
        requests.append(item)
        sleep(0.45)
    present = Counter(str(row['native_fee_rate_bps']) if row['native_fee_rate_bps'] is not None else 'null' for row in captured)
    if any(row['native_fee_rate_bps'] == 0 and row['fee_collateral_atoms_observed'] > 0 for row in captured):
        pattern = 'zero_ws_reported_value_despite_positive_actual_fee'
    elif captured and len(present) == 1:
        pattern = 'common_field_value_on_observed_sample_no_tariff_inference'
    else:
        pattern = 'mixed_or_unverified_no_tariff_inference'
    with TemporaryDirectory(dir=ROOT) as stage:
        dest = Path(stage) / OUTPUT.name
        dest.mkdir()
        hashes = {}
        for filename, value in (('source_authority_and_optional_constraints.json', cap_explainer()),
                                ('observed_native_fee_metadata.json', captured), ('part_projection_receipts.json', requests)):
            payload = (json.dumps(value, indent=2, sort_keys=True) + '\n').encode()
            (dest / filename).write_bytes(payload)
            hashes[filename] = digest(payload)
        receipt = {'status': 'six_prior_fee_fields_reconciled' if len(captured) == 6 else 'known_fee_fields_partly_unverified',
                   'recorded_at_utc': datetime.now(UTC).isoformat(), 'runner': str(Path(__file__).resolve()),
                   'runner_sha256': digest(Path(__file__).read_bytes()), 'input_files_sha256': digests, 'files_sha256': hashes,
                   'date_scope_et': list(EXPECTED_DATE_COUNTS), 'roster_conditions': conditions, 'previously_known_fee_points': 6,
                   'exact_rows_reconciled': len(captured), 'native_field_counts': dict(present), 'observed_field_interpretation': pattern,
                   'cash_transfer_backed_rows': sum(row['aggregate_cash_transfer_verified'] for row in captured),
                   'historic_tariff_intervals_authenticated': 0, 'historic_quote_parameter_admissions_changed': 0,
                   'source_columns': list(COLUMNS), 'one_range_reader_cap_bytes_per_part': HELPER['BYTE_CAP'],
                   'part_attempts': sum(row['status'] in {'exact_projection_verified', 'provider_or_projection_unverified'} for row in requests),
                   'range_bytes_requested': sum(row.get('range_bytes_requested', 0) for row in requests), 'retried_source_failures': 0,
                   'price_size_columns_read': False, 'settlement_outcomes_read': False, 'additional_trades_discovered': 0,
                   'rpc_calls': 0, 'model_calls': 0, 'orders_simulated': 0,
                   'limits': ['Exact previously verified trade identities only. The provider stores a venue WS field, not the contemporaneous condition-level configuration or an exhaustive market time series.',
                              'The verified operator-charged cash amount is independent of the feed field. No rounding rule, active order grid or minimum order size is inferred.',
                              'A failed/missing exact target remains unverified. No vendor sidecar, fee endpoint, or global fee cap RPC was used.']}
        (dest / 'completion.json').write_text(json.dumps(receipt, indent=2, sort_keys=True) + '\n')
        dest.rename(OUTPUT)
    print(f"exact_fee_metadata={len(captured)}/6 values={dict(present)} cash_confirmed={receipt['cash_transfer_backed_rows']}", flush=True)


if __name__ == '__main__':
    main()
