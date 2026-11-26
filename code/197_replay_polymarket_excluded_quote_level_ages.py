import argparse
from datetime import UTC, datetime
from decimal import Decimal
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
CAPTURE_PATH = HERE / '196_check_excluded_public_capture_continuation.py'
CAPTURE = runpy.run_path(str(CAPTURE_PATH))
REPLAY, CHECKER, ROOT, BEFORE, AFTER, digest, require = (CAPTURE[key] for key in (
    'REPLAY', 'CHECKER', 'ROOT', 'BEFORE', 'AFTER', 'digest', 'require'))
OBSERVER = runpy.run_path(str(CHECKER['OBSERVER']))
INPUT = CAPTURE['OUTPUT']
INPUT_PIN = '83237cb1df2a141bf4ab9378f22cd9c101a10dd7474c2876e7ae4a7124756a9c'
OUTPUT = ROOT / 'polymarket_excluded_quote_level_ages_20261126'
encode = REPLAY['encode']
SIDES = ('bids', 'asks')


def level_sources(frames, roster):
    books = {}
    for frame in frames:
        if frame['source'] != 'polymarket' or frame['kind'] != 'received_text':
            continue
        for event in CAPTURE['BASE']['market_events'](frame['payload']['raw_text'].encode(), roster):
            if event['event_type'] not in ('book', 'price_change'):
                continue
            kind, _, updated, _ = OBSERVER['book_updates'](event, roster)
            for asset, operations in updated.items():
                if kind == 'snapshot':
                    books[asset] = {side: {} for side in SIDES}
                require(asset in books, 'Price delta cannot supply a missing book snapshot')
                for side, price, size in operations:
                    levels = books[asset][side]
                    if size == 0:
                        levels.pop(price, None)
                    else:
                        levels[price] = (size, frame)
    return books


def make_view(frames, projected, roster, marker):
    cutoff = marker['clock'][BEFORE]
    raw_prefix, market_prefix = REPLAY['prefix'](frames, projected, cutoff)
    books, views, _ = REPLAY['market_block'](OBSERVER, market_prefix, roster, cutoff)
    independent, _, _ = CHECKER['independent_books'](frames, projected, roster, cutoff)
    prefix_only, _, _ = CHECKER['independent_books'](raw_prefix, market_prefix, roster, cutoff)
    require(views == independent == prefix_only, 'Order books differ between replay paths or when the suffix is removed')
    lineage = level_sources(raw_prefix, roster)
    points = {}
    for asset, book in books.items():
        require(book['status'] == 'two_sided_local_view', 'The public sample no longer has two displayed sides')
        points[asset] = {}
        for side in SIDES:
            book_levels = {Decimal(price): Decimal(size) for price, size in book[side]}
            require(book_levels == {price: size for price, (size, _) in lineage[asset][side].items()},
                    'Per-level provenance reconstruction disagrees with the two book replays')
            price = book[side][0][0]
            _, source = lineage[asset][side][Decimal(price)]
            touch_age = cutoff - source['clock'][AFTER]
            side_age = book['local_side_age_ns'][side]
            require(0 < side_age <= touch_age, 'A retained level cannot precede its own evidence or exceed its side clock')
            points[asset][side] = {'price': price, 'size': book[side][0][1], 'latest_side_observation_age_ns': side_age,
                                  'latest_explicit_touch_level_observation_age_ns': touch_age,
                                  'touch_level_frame_sequence': source['sequence'], 'touch_level_frame_sha256': source['sha256']}
    return raw_prefix, books, points


def changes(previous, current):
    rows = []
    for asset in current:
        for side in SIDES:
            before = dict(map(tuple, previous[asset][side]))
            after = dict(map(tuple, current[asset][side]))
            for price in sorted(before.keys() | after.keys(), key=Decimal):
                if before.get(price) != after.get(price):
                    rows.append({'asset_id': asset, 'side': side, 'price': price,
                                 'previous_size': before.get(price), 'current_size': after.get(price)})
    return rows


def derive():
    receipt_bytes = (INPUT / 'completion.json').read_bytes()
    require(digest(receipt_bytes) == INPUT_PIN, 'Previously retained transport receipt changed')
    receipt = json.loads(receipt_bytes)
    require(receipt['state'] == 'bounded_continuation_finished' and receipt['sample_excluded_from_eval']
            and receipt['research_contracts_subscribed'] == 0, 'Expected only the excluded completed transport session')
    CAPTURE['run'](INPUT, True)
    source = INPUT / 'frames.jsonl'
    frames = CHECKER['load_lines'](source)
    roster = frames[0]['payload']['roster']
    final_minutes = [row for row in frames if row['kind'] == 'common_marker']
    require(len(final_minutes) == 1, 'Expected a unique initial readiness marker')
    marker = final_minutes[0]
    minute_end = marker['payload']['planned_minute_end_ms']
    phase_markers = [marker, *(row for row in frames if row['kind'] == 'transport_checkpoint')]
    require(len(phase_markers) == 4, 'Expected readiness plus the three actual follow-up markers')
    projected = CHECKER['projection'](frames)
    rows, previous = [], None
    for index, mark in enumerate(phase_markers):
        raw_prefix, books, points = make_view(frames, projected, roster, mark)
        source_frame, spot = REPLAY['extract_spot'](raw_prefix, minute_end, mark['clock'][BEFORE])
        require(source_frame is not None and source_frame['sequence'] == marker['payload']['binance_final_sequence'],
                'Earlier finalized BTC minute must remain bound to the original frame')
        spot_count = 0
        for row in raw_prefix:
            if row['source'] == 'binance' and row['kind'] == 'received_text':
                native = CHECKER['native_spot'](row['payload']['raw_text'])
                spot_count += native['native_final_flag']
        row = {'offset_seconds': 0 if index == 0 else mark['payload']['seconds_after_local_readiness'],
               'source_marker_sequence': mark['sequence'], 'prefix_last_sha256': raw_prefix[-1]['sha256'],
               'retained_finalized_btc_minute_frames': spot_count, 'selected_finalized_btc_frame_sha256': source_frame['sha256'],
               'btc_minute_local_observation_age_ns': spot['local_receipt_age_ns'], 'touch_by_asset': points,
               'changed_levels_since_previous_marker': [] if previous is None else changes(previous, books)}
        rows.append(row)
        previous = books
    touches = [side for row in rows for token in row['touch_by_asset'].values() for side in token.values()]
    side_count = len(rows[-1]['touch_by_asset']) * len(SIDES)
    return rows, {'markers': len(rows), 'sides_per_marker': side_count,
                  'distinct_original_frames_for_best_levels': len({side['touch_level_frame_sequence'] for side in touches}),
                  'level_changes_after_initial_readiness': sum(len(row['changed_levels_since_previous_marker']) for row in rows),
                  'latest_marker_youngest_side_ns': min(side['latest_side_observation_age_ns'] for side in touches[-side_count:]),
                  'latest_marker_youngest_touch_level_ns': min(side['latest_explicit_touch_level_observation_age_ns'] for side in touches[-side_count:]),
                  'latest_marker_oldest_touch_level_ns': max(side['latest_explicit_touch_level_observation_age_ns'] for side in touches[-side_count:]),
                  'distinct_finalized_btc_frames_selected': len({row['selected_finalized_btc_frame_sha256'] for row in rows})}, receipt


def run(output, verify):
    rows, summary, input_receipt = derive()
    name = 'excluded_touch_level_age_by_checkpoint.json'
    body = encode(rows)
    status = {'state': 'excluded_public_book_and_touch_ages_reconstructed', 'coverage': summary,
              'input_receipt_sha256': INPUT_PIN, 'input_journal_sha256': input_receipt['journal_sha256'],
              'source_code_sha256': {str(path): digest(path.read_bytes()) for path in (Path(__file__).resolve(), CAPTURE_PATH,
                                     CAPTURE['REPLAY_PATH'], REPLAY['CHECKER_PATH'], Path(CHECKER['OBSERVER']), Path(OBSERVER['BOOK_REPLAY']))},
              'files_sha256': {name: digest(body)}, 'sample_excluded_from_evaluation': True, 'new_network_requests': 0,
              'model_calls': 0, 'orders_sent': 0, 'formal_prospective_trials_started': 0,
              'limits': ['Observed age is elapsed local monotonic time since a retained message explicitly supplied the side or level.',
                         'A recent message deeper in one side can leave the best level unchanged. Recorded ages do not determine a formal freshness limit.',
                         'Both native books and the observed BTC minute belong to one excluded public example. No executable order arrival or fill is inferred.']}
    if verify:
        saved = json.loads((output / 'completion.json').read_bytes())
        require((output / name).read_bytes() == body and saved == status | {'recorded_at_utc': saved['recorded_at_utc']},
                'Stored quote-level reconstruction no longer reproduces')
        return saved
    require(not output.exists(), 'Output already exists')
    with TemporaryDirectory(prefix='sw-touch-level-replay-', dir=output.parent) as scratch:
        stage = Path(scratch) / output.name
        stage.mkdir()
        receipt = status | {'recorded_at_utc': datetime.now(UTC).isoformat()}
        (stage / name).write_bytes(body)
        (stage / 'completion.json').write_bytes(encode(receipt))
        stage.rename(output)
    return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=OUTPUT)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    print(json.dumps(run(args.output, args.verify)['coverage'], sort_keys=True, indent=2))
