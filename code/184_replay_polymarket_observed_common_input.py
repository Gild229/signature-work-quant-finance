import argparse
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
import json
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
CHECKER_PATH = HERE / '169_verify_polymarket_binance_complete_observer.py'
CHECKER = runpy.run_path(str(CHECKER_PATH))
ROOT = CHECKER['ROOT']
SOURCE = CHECKER['DEFAULT_INPUT']
OUTPUT = ROOT / 'polymarket_observed_common_input_20261126'
CAPTURE_SHA = '84da32c362a0c99620351d391a4f595015286cd8b6591429cc5b3488b65677be'
VERIFICATION_SHA = 'a42d755b5563ca5718f4bdca49e139cc585286b3f0e86c593a0c4e169366ba87'
NS = 'monotonic_after_wall_read_ns'
SPOT_FIELDS = {'open_usdt': 'o', 'high_usdt': 'h', 'low_usdt': 'l', 'close_usdt': 'c',
               'base_volume_btc': 'v', 'quote_volume_usdt': 'q'}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(raw):
    return sha256(raw).hexdigest()


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def read(path, pin, source_files):
    raw = path.read_bytes()
    require(digest(raw) == pin, f'Observed source differs: {path.name}')
    source_files[str(path)] = pin
    return raw


def prefix(frames, projected, cutoff_ns):
    raw = [row for row in frames if row['clock'][NS] < cutoff_ns]
    market = [row for row in projected if row['monotonic_ns'] < cutoff_ns]
    require([row['sequence'] for row in raw] == list(range(len(raw)))
            and [row['local_sequence'] for row in market] == list(range(len(market))), 'Noncontiguous local prefix')
    return raw, market


def extract_spot(frames, planned_end, cutoff_ns):
    finalized = []
    for frame in frames:
        if frame['source'] != 'binance' or frame['kind'] != 'received_text':
            continue
        raw = frame['payload']['raw_text']
        times = CHECKER['native_spot'](raw)
        if not times['native_final_flag'] or times['nominal_end_exclusive_ms'] != planned_end:
            continue
        bar = CHECKER['decode'](raw)['k']
        values = {canonical: bar[wire] for canonical, wire in SPOT_FIELDS.items()}
        low, high, volume, quote = map(Decimal, (bar['l'], bar['h'], bar['v'], bar['q']))
        require(low * volume <= quote <= high * volume, 'Native quote and base quantities are outside the candle envelope')
        finalized.append((frame, {'symbol': 'BTCUSDT', 'interval': '1m', **times, **values,
                                  'local_receipt_age_ns': cutoff_ns - frame['clock'][NS]}))
    require(len(finalized) <= 1, 'Ambiguous finalized bar in this one-minute sample')
    return finalized[0] if finalized else (None, None)


def market_block(observer, projected, roster, cutoff_ns):
    if not projected:
        return {}, {}, {}
    view, counts, _ = observer['observe'](projected, roster, projected[-1]['local_sequence'])
    books = {}
    for asset, state in view.items():
        sides = state['side_sources'] if state['status'] == 'two_sided_local_view' else {}
        ages = {side: cutoff_ns - item['received_monotonic_ns'] for side, item in sides.items()}
        require(all(age > 0 for age in ages.values()), 'Book side source cannot be at or after the shared cutoff')
        books[asset] = {key: state[key] for key in ('condition_id', 'status', 'bids', 'asks')}
        books[asset]['local_side_age_ns'] = ages
    return books, view, counts


def build_packet(observer, frames, projected, session, cutoff_ns):
    raw_prefix, market_prefix = prefix(frames, projected, cutoff_ns)
    final_frame, bar = extract_spot(raw_prefix, session['planned_minute_end_ms'], cutoff_ns)
    books, views, counts = market_block(observer, market_prefix, session['roster'], cutoff_ns)
    source_counts = Counter(frame['source'] for frame in raw_prefix if frame['kind'] == 'received_text')
    packet = {'schema': 'excluded_live_transport_common_input_v1',
              'scope': 'one previously captured public example, excluded from evaluation',
              'local_cutoff_monotonic_ns': cutoff_ns, 'market': books, 'btc_spot_finalized_1m': bar,
              'formal_input_eligible': False}
    lineage = {'cutoff_monotonic_ns': cutoff_ns, 'prefix_records': len(raw_prefix),
               'source_application_records': dict(source_counts),
               'prefix_last_combined_sha256': raw_prefix[-1]['sha256'] if raw_prefix else None,
               'market_prefix_last_projected_sha256': market_prefix[-1]['sha256'] if market_prefix else None,
               'spot_status': 'retained_final' if bar is not None else 'final_not_locally_available',
               'final_spot_record_sha256': final_frame['sha256'] if final_frame else None,
               'final_spot_raw_sha256': final_frame['payload']['raw_sha256'] if final_frame else None,
               'book_view_sha256': {asset: digest(CHECKER['canonical'](book).encode()) for asset, book in views.items()},
               'diagnostic_market_counts': dict(counts)}
    return packet, lineage


def derive():
    source_files = {}
    capture = json.loads(read(SOURCE / 'completion.json', CAPTURE_SHA, source_files))
    verified = json.loads(read(SOURCE / 'independent_verification.json', VERIFICATION_SHA, source_files))
    for path, sha in verified['code_paths_sha256'].items():
        read(Path(path), sha, source_files)
    for path, sha in capture['source_paths_sha256'].items():
        read(Path(path), sha, source_files)
    raw = {leaf: read(SOURCE / leaf, sha, source_files) for leaf, sha in capture['files_sha256'].items()}
    frames = [CHECKER['decode'](line) for line in raw['frames.jsonl'].splitlines()]
    projected = [CHECKER['decode'](line) for line in raw['polymarket_journal.jsonl'].splitlines()]
    session = CHECKER['decode'](raw['session.json'])
    observer = runpy.run_path(str(CHECKER['OBSERVER']))
    recomputed = CHECKER['verify_objects'](frames, session, projected, capture, observer)
    require(capture['sample_excluded_from_evaluation'] is True and capture['research_contracts_subscribed'] == 0
            and recomputed['reconstruction_claimed'] and recomputed['independent_replay_matches_121']
            and all(recomputed[key] == verified[key] for key in ('marker_sha256', 'common_marker_clock',
                'native_finalized_spot', 'independent_native_book_views', 'market_application_combined_sequences')),
            'Live transport receipt or independently rebuilt source changed')
    marker = frames[session['common_marker_sequence']]
    cutoff = marker['clock']['monotonic_before_wall_read_ns']
    observed_final = frames[recomputed['native_finalized_spot']['combined_sequence']]
    observed_last_market = frames[recomputed['market_application_combined_sequences'][-1]]
    final_receipt = observed_final['clock'][NS]
    last_market = observed_last_market['clock'][NS]
    require(last_market < final_receipt < cutoff, 'Planned boundary order differs')

    def candidate(boundary):
        full = build_packet(observer, frames, projected, session, boundary)
        pre_frames, pre_market = prefix(frames, projected, boundary)
        recompute = build_packet(observer, pre_frames, pre_market, session, boundary)
        require(encode(full) == encode(recompute), 'Post-cutoff suffix affected a derived packet')
        return full

    packet, lineage = candidate(cutoff)
    (tied_packet, tied_lineage) = candidate(final_receipt)
    (admitted_packet, admitted_lineage) = candidate(final_receipt + 1)
    (_, before_update) = candidate(last_market)
    (_, after_update) = candidate(last_market + 1)
    require(tied_packet['btc_spot_finalized_1m'] is None and admitted_packet['btc_spot_finalized_1m'] is not None
            and len(tied_lineage['book_view_sha256']) == 2
            and tied_lineage['book_view_sha256'] == admitted_lineage['book_view_sha256'] == lineage['book_view_sha256']
            and before_update['book_view_sha256'] != after_update['book_view_sha256']
            and lineage['source_application_records'] == {'binance': 15, 'polymarket': 7},
            'Expected observed local transition did not hold')
    require(all(packet['market'][asset]['status'] == 'two_sided_local_view'
                and lineage['book_view_sha256'][asset] == view['normalized_view_sha256']
                and packet['market'][asset]['local_side_age_ns'] == view['last_observed_side_age_ns_at_local_marker']
                for asset, view in verified['independent_native_book_views'].items()),
            'Shared native market payload disagrees with independent reconstruction')
    marks = {name: value for name, value in [('native_market_update_tie', before_update), ('one_ns_after_market_update', after_update),
                                              ('final_btc_receipt_tie', tied_lineage), ('one_ns_after_final_btc_receipt', admitted_lineage),
                                              ('recorded_common_marker', lineage)]}
    shared_digest = digest(encode(packet))
    handoff = {'scope': packet['scope'], 'common_payload_sha256': shared_digest,
               'method_input_references': {arm: {'same_payload_sha256': shared_digest, 'request_sent': False}
                                           for arm in ('agent', 'kalman')},
               'cutoff_checks': marks, 'strict_prefix_standalone_matches_all_checks': True,
               'historical_or_prospective_admission': False}
    return {'observed_common_packet.json': encode(packet), 'common_input_lineage.json': encode(handoff)}, source_files, lineage


def run(output, verify):
    leaves, sources, lineage = derive()
    receipt = {'state': 'same_cutoff_actual_transport_packet_materialized_offline', 'recorded_at_utc': datetime.now(UTC).isoformat(),
               'sample_excluded_from_evaluation': True, 'checked_receipt_cutoffs': 5,
               'token_books_in_shared_packet': len(lineage['book_view_sha256']), 'finalized_btc_minutes_in_shared_packet': 1,
               'application_records_by_source': lineage['source_application_records'],
               'source_files_sha256': sources, 'files_sha256': {name: digest(raw) for name, raw in leaves.items()},
               'runner_sha256': digest(Path(__file__).read_bytes()), 'formal_input_admissions': 0,
               'method_calls': 0, 'network_requests': 0, 'orders_sent': 0, 'strategy_scores': 0,
               'limits': ['Local monotonic receipt ordering for one excluded sample; exchange-wide completeness and cross-clock UTC alignment are unverified.',
                          'The packet carries displayed books and a finalized candle. It does not choose freshness, execution, or trading rules.']}
    if verify:
        saved = json.loads((output / 'completion.json').read_bytes())
        require(all((output / name).read_bytes() == raw for name, raw in leaves.items())
                and all(saved[key] == value for key, value in receipt.items() if key != 'recorded_at_utc'),
                'Retained common input replay differed')
        return saved
    require(not output.exists(), 'Output already exists')
    with TemporaryDirectory(prefix='sw-observed-input-', dir=output.parent) as scratch:
        stage = Path(scratch) / output.name
        stage.mkdir()
        for name, raw in leaves.items():
            (stage / name).write_bytes(raw)
        (stage / 'completion.json').write_bytes(encode(receipt))
        require(not output.exists(), 'Output appeared during local replay')
        stage.rename(output)
    return receipt


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    receipt = run(args.output, args.verify)
    print(receipt['state'], receipt['checked_receipt_cutoffs'], receipt['formal_input_admissions'])


if __name__ == '__main__':
    main()
