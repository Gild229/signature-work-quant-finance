import argparse
import csv
from datetime import UTC, datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path


ROOT = Path.home() / 'Documents/ChatGPT/SW/evidence/restart_20261009'
INVENTORY = Path('polymarket_observed_cash_witness_inventory_20261126/completion.json')
ASKS_22 = Path('polymarket_nov22_reported_best_ask_20261126')
DAYS = ('21', '22', '24')
UNITS = {'retained_p_strict_interior', 'retained_p_start_millisecond_ties', 'retained_p_end_millisecond_ties'}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read(path, sources):
    sources[str(path)] = digest(path)
    return json.loads(path.read_bytes())


def time(value):
    point = datetime.fromisoformat(value)
    require(point.utcoffset() == UTC.utcoffset(point), 'Evidence time must use UTC')
    return point


def intervals(sources, root):
    entries = {}
    for day in DAYS:
        path = root / f'polymarket_nov{day}_book_trade_interval_20261126/completion.json'
        if not path.is_file():
            continue
        receipt = read(path, sources)
        for name, expected in receipt['files_sha256'].items():
            artifact = path.parent / name
            require(digest(artifact) == expected, 'Interval artifact differs from its receipt')
            sources[str(artifact)] = expected
        complete = receipt.get('projection_complete', receipt['status'] in {
            'no_observed_retained_p_interior_updates', 'observed_retained_p_interior_updates',
        })
        entries['2026-11-' + day] = (receipt, complete)
    return entries


def checked_interval(case, book, check):
    receipt, complete = check
    if not complete:
        return None, None, None
    start, finish = map(time, receipt['interval_utc'])
    require(start == time(book['book_received_at_utc']) and finish == time(case['trade_receipt_utc']),
            'Projected interval does not bind the displayed book and charged-fee trade clocks')
    anchors = receipt['anchors']
    require(anchors['asset_id'] == case['identity']['asset_id'] and anchors['condition_id'] == case['identity']['condition_id']
            and anchors['start_book_ordinal'] == book['book_ordinal'] and anchors['end_trade_ordinal'] == book['trade_ordinal'],
            'Projected interval binds a different displayed book or trade identity')
    counts = receipt['counts']
    require(UNITS <= counts.keys() and all(type(counts[key]) is int and counts[key] >= 0 for key in UNITS),
            'Retained same-observer update data are incomplete or invalid')
    return counts['retained_p_strict_interior'], counts['retained_p_start_millisecond_ties'], counts['retained_p_end_millisecond_ties']


def export_rows(sources, root=ROOT):
    inventory = read(root / INVENTORY, sources)
    checks = intervals(sources, root)
    ask_receipt = read(root / ASKS_22 / 'completion.json', sources)
    ask_file = root / ASKS_22 / 'exact_reported_best_asks.json'
    require(digest(ask_file) == ask_receipt['files_sha256'][ask_file.name] and not ask_receipt['capture_continuity_verified'],
            'The reported best-ask result does not match its limited receipt')
    asks = read(ask_file, sources)
    require(len(asks) == ask_receipt['exact_updates'] and all(row['is_primary_copy'] and row['update_side'] == 'ask'
            and row['clock_window'] == 'strict_interior' for row in asks), 'Expected the bound strict interior ask updates')
    rows = []
    for case in inventory['cases']:
        books = case['prior_native_same_observer_books']
        if not books:
            continue
        require(len(books) == 1 and case['cash_transfer_confirmation_present'],
                'This table reports one independently bound quote and confirmed fee per observed case')
        book = books[0]
        date = case['identity']['event_date_et']
        count, starts, ends = checked_interval(case, book, checks[date]) if date in checks else (None, None, None)
        charged = Decimal(case['paid_fee_atoms']).scaleb(-case['collateral_decimals'])
        known_asks = [Decimal(row['reported_best_ask']) for row in asks if row['reported_best_ask'] is not None] if date == '2026-11-22' else []
        match = None
        if date == '2026-11-22':
            require(Decimal(book['best_ask'][0]) == Decimal(ask_receipt['comparison_direct_book_best_ask']),
                    'The compared best ask must bind the original direct book')
            match = sum(value == Decimal(book['best_ask'][0]) for value in known_asks)
        rows.append({'date_et': date, 'before_development_cutoff': case['trade_received_before_development_decision_cutoff'],
                     'collector_lead_ms': book['collector_lead_ms'], 'venue_lead_ms': book['venue_lead_ms'],
                     'charged_fee_pUSD': format(charged, 'f'), 'same_observer_interior_updates': count,
                     'same_observer_start_boundary_candidates': starts, 'same_observer_end_boundary_candidates': ends,
                     'interior_ask_records_with_reported_best_ask': len(known_asks) if date == '2026-11-22' else None,
                     'reported_best_asks_equal_to_earlier_direct_book': match,
                     'earlier_direct_book_best_ask': book['best_ask'][0],
                     'book_ordinal': book['book_ordinal'], 'trade_ordinal': book['trade_ordinal']})
    require(len(rows) == inventory['cases_with_bound_earlier_native_book'] and rows, 'Observed-case count changed')
    return rows


def latex_table(rows):
    header = r'Date (ET) & \shortstack{Before\\cutoff} & \shortstack{Recorder\\lead (ms)} & \shortstack{Venue\\lead (ms)} & \shortstack{Paid fee\\(pUSD)} & \shortstack{Interior\\updates} \\'
    body = []
    for row in rows:
        count = row['same_observer_interior_updates']
        values = [row['date_et'], 'Yes' if row['before_development_cutoff'] else 'No', str(row['collector_lead_ms']),
                  str(row['venue_lead_ms']), row['charged_fee_pUSD'], '--' if count is None else str(count)]
        body.append(' & '.join(values) + r' \\')
    nov22, = (row for row in rows if row['date_et'] == '2026-11-22')
    ask_count = nov22['interior_ask_records_with_reported_best_ask']
    matched_count = nov22['reported_best_asks_equal_to_earlier_direct_book']
    ask_note = (f'On November 22, {matched_count} of {ask_count} reported best asks in the interior ask updates '
                f'equalled the prior direct book comparison price of {nov22["earlier_direct_book_best_ask"]} pUSD. ')
    return '\n'.join([
        r'\begin{table}[tbp]', r'\centering', r'\small',
        r'\caption{Earlier native order-book observations paired with confirmed charged fees in the development sample.}',
        r'\label{tab:development-quote-fee-cases}', r'\begin{tabular}{lcrrrr}', r'\toprule', header, r'\midrule', *body,
        r'\bottomrule', r'\end{tabular}', r'\par\smallskip',
        r'\parbox{0.98\linewidth}{\footnotesize The development cutoff is 11:00 UTC on each event date. '
        r'Each lead measures the difference between the archived book and trade clocks. '
        r'Interior updates count retained primary-recorder records strictly between the two endpoints in the audited source. '
        r'A dash denotes no completed projection for that interval. ' + ask_note
        + r'A zero count leaves stream continuity unverified.}',
        r'\end{table}', '',
    ])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--evidence-root', type=Path, default=ROOT)
    args = parser.parse_args()
    sources = {}
    data = export_rows(sources, args.evidence_root.resolve())
    args.output.mkdir(parents=True, exist_ok=True)
    csv_path = args.output / 'observed_quote_fee_cases.csv'
    with csv_path.open('w', newline='', encoding='utf-8') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(data[0]))
        writer.writeheader()
        writer.writerows(data)
    tex_path = args.output / 'observed_quote_fee_cases.tex'
    tex_path.write_text(latex_table(data), encoding='utf-8')
    result = {'status': 'fact_table_exported_from_development_receipts', 'recorded_at_utc': datetime.now(UTC).isoformat(),
              'case_rows': len(data), 'intervals_with_completed_projection': sum(row['same_observer_interior_updates'] is not None for row in data),
              'cases_before_development_cutoff': sum(row['before_development_cutoff'] for row in data),
              'market_returns_reported': 0, 'orders_simulated': 0, 'source_sha256': sources,
              'runner_sha256': digest(Path(__file__)), 'files_sha256': {path.name: digest(path) for path in (csv_path, tex_path)}}
    (args.output / 'completion.json').write_text(json.dumps(result, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    print(f"{result['case_rows']} observed cases, {result['intervals_with_completed_projection']} projected intervals")


if __name__ == '__main__':
    main()
