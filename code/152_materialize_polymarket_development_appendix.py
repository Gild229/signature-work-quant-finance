import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path


EVIDENCE = Path('evidence/restart_20261009')
PAIRED = Path('work/polymarket_observed_development_20261126/paired/paired_outputs.csv')
WORKSPACE = Path('deliverables/Signature_Work_Overleaf_2026-11-06')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def load_source(root, name, sources, expected=None):
    raw = (root / name).read_bytes()
    actual = digest(raw)
    require(expected is None or actual == expected, f'Evidence digest mismatch: {name}')
    sources[str(name)] = actual
    return raw


def development_rows(root, sources):
    pilot = json.loads(load_source(root, EVIDENCE / 'polymarket_observed_development_20261126/completion.json', sources))
    source_folder = EVIDENCE / 'polymarket_shared_benchmark_inputs_20261125'
    source_receipt = source_folder / 'completion.json'
    source_record = json.loads(load_source(root, source_receipt, sources, pilot['files_sha256'][str(source_receipt)]))
    manifest_name = 'local_pairing_manifest.json'
    manifest = json.loads(load_source(root, source_folder / manifest_name, sources, source_record['files_sha256'][manifest_name]))
    require(not any(pilot[key] for key in ('scoring_performed', 'formal_protocol_frozen', 'settlement_label_files_accessed')),
            'The appendix requires unscored development evidence')
    require(manifest['input_ledger_id'] == pilot['input_ledger_id'], 'Pairing manifest belongs to a different ledger')
    expected = {(event['event_date_et'], case): (condition, event['decision_time_utc'], event['file_sha256'])
                for event in manifest['events'] for case, condition in event['case_to_condition'].items()}
    require(len(expected) == pilot['contracts'], 'Duplicate or missing expected contract')
    counts = {event['event_date_et']: Counter() for event in manifest['events']}
    raw = load_source(root, PAIRED, sources, pilot['files_sha256'][str(PAIRED)])
    for row in csv.DictReader(raw.decode().splitlines()):
        date, case = row['event_date_et'], row['case_id']
        require(expected.pop((date, case), None) == (row['condition_id'], row['cutoff_utc'], row['input_packet_sha256']),
                f'Duplicate, unknown or mismatched paired output: {date} {case}')
        status = row['agent_status']
        require(status in ('valid', 'abstained') and status == row['kalman_status'], 'Unexpected pairing status')
        present = (bool(row['agent_p_yes']), bool(row['kalman_yes_trade_price_proxy']))
        require(present == (status == 'valid',) * 2, 'Status and output presence disagree')
        counts[date][status] += 1
    require(not expected and len(counts) == pilot['verified_same_packet_per_event'] == pilot['event_groups'],
            'Some contract rows or event dates are missing')
    totals = sum(counts.values(), Counter())
    require(totals == {'valid': pilot['both_outputs_valid'], 'abstained': pilot['both_abstained']}, 'Counts disagree with the run receipt')
    return counts, totals


def tex_rows(counts, totals):
    end = r'\\'
    rows = [r'\begin{tabular}{lrrr}', r'\toprule',
            f'Event date (ET) & Contracts & Both outputs valid & Both abstained {end}', r'\midrule']
    rows.extend(f"{date} & {values.total()} & {values['valid']} & {values['abstained']} {end}"
                for date, values in sorted(counts.items()))
    rows.extend([r'\midrule', f"Total & {totals.total()} & {totals['valid']} & {totals['abstained']} {end}",
                 r'\bottomrule', r'\end{tabular}'])
    return ('\n'.join(rows) + '\n').encode()


def materialize(root, output):
    sources = {}
    counts, totals = development_rows(root, sources)
    assets = {'tables/polymarket_paired_output_counts.tex': tex_rows(counts, totals)}
    selected = (
        ('polymarket_nov21_24_coverage_figure_20261126', 'development_evidence_coverage.pdf', 'figures'),
        ('polymarket_observed_quote_fee_table_20261126', 'observed_quote_fee_cases.tex', 'tables'),
    )
    for folder, filename, destination in selected:
        path = EVIDENCE / folder
        source = json.loads(load_source(root, path / 'completion.json', sources))
        raw = load_source(root, path / filename, sources, source['files_sha256'][filename])
        if filename.endswith('.tex'):
            declaration = br'\begin{table}[tbp]'
            closing = br'\end{table}'
            require(raw.count(declaration) == raw.count(closing) == 1, 'Unexpected quote table structure')
            raw = raw.replace(declaration, br'\begin{fixedtable}', 1).replace(closing, br'\end{fixedtable}', 1)
        assets[f'{destination}/{filename}'] = raw
    for name, raw in assets.items():
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    return {'source_sha256': sources, 'assets_sha256': {name: digest(raw) for name, raw in assets.items()},
            'event_groups': len(counts), 'contract_rows': totals.total(), 'both_outputs_valid': totals['valid'],
            'both_abstained': totals['abstained'], 'model_calls': 0, 'new_scores_or_returns': 0}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    output = args.output if args.output is not None else args.root / WORKSPACE
    print(json.dumps(materialize(args.root, output), indent=2))


if __name__ == '__main__':
    main()
