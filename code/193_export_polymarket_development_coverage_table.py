import argparse
from hashlib import sha256
import json
from pathlib import Path


PROJECT = Path.home() / 'Documents/ChatGPT/SW'
EVIDENCE = PROJECT / 'evidence/restart_20261009'
TABLE = PROJECT / 'deliverables/Signature_Work_Overleaf_2026-11-06/tables/polymarket_development_execution_coverage.tex'
SOURCES = {
    'asof': (EVIDENCE / 'polymarket_asof_mark_reuse_20261126/completion.json',
             '72a9ee9f077fd666c8b42f4f453cb1f6d498d1f07ad66e450caf2a5f852a882e'),
    'books': (EVIDENCE / 'polymarket_exact_roster_execution_evidence_20261126/completion.json',
              'ff49cb9f6c6eb31723a3a71834d09b943b08f72b958a05ab26534c7a15363e6f'),
}
EARLY = 'per_case_onchain_second_aggregated'
LATER = 'native_trade_archive_receipt_relative_ms'
AGE_MINUTES = (1, 5, 15, 30, 120)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(raw):
    return sha256(raw).hexdigest()


def table_bytes():
    receipts = {}
    for key, (path, pin) in SOURCES.items():
        raw = path.read_bytes()
        require(digest(raw) == pin, f'Unexpected source version: {path.name}')
        receipts[key] = json.loads(raw)
    asof = receipts['asof']
    books = receipts['books']
    cohorts = [asof['clock_separated_cohorts'][clock] for clock in (EARLY, LATER)]
    execution = books['coverage_totals']
    require(not asof['age_or_horizon_selected'] and not (books['formal_scoring_runs'] or asof['formal_scoring_runs'])
            and sum(row['events'] for row in cohorts) == execution['events'] == 18
            and sum(row['conditions'] for row in cohorts) == execution['conditions'] == 198,
            'Development data scope differs across sources')
    age_counts = [row['horizon_by_max_age']['300'] for row in cohorts]
    denominators = [row['60']['candidate_contract_origins'] for row in age_counts]
    end = r'\\'
    rows = [
        r'\begin{table}[tbp]',
        r'\centering\small',
        r'\caption{Timestamp and order-book coverage in the Polymarket development sample.}',
        r'\label{tab:polymarket-development-execution-coverage}',
        r'\begin{tabular}{@{}lrrrr@{}}',
        r'\toprule',
        rf'\multicolumn{{5}}{{@{{}}l}}{{\textbf{{A. Five-minute intervals with observations at both endpoints}}}} {end}',
        rf' & \multicolumn{{2}}{{c}}{{Earlier {cohorts[0]["events"]} events}} & \multicolumn{{2}}{{c@{{}}}}{{Later {cohorts[1]["events"]} events}} {end}',
        r'\cmidrule(lr){2-3}\cmidrule(l){4-5}',
        f'Maximum age at each endpoint & Newer & Reused & Newer & Reused {end}',
        r'\midrule',
    ]
    for minutes in AGE_MINUTES:
        counts = [row[str(minutes * 60)] for row in age_counts]
        require([row['candidate_contract_origins'] for row in counts] == denominators, 'Diagnostic denominator changed with age')
        values = [f'{row[field]:,}' for row in counts for field in ('refreshed_timestamp', 'reused_timestamp')]
        rows.append(' & '.join([f'{minutes} min', *values]) + f' {end}')
    rows.extend([
        r'\addlinespace',
        rf'Candidate contract intervals & \multicolumn{{2}}{{r}}{{{denominators[0]:,}}} & \multicolumn{{2}}{{r@{{}}}}{{{denominators[1]:,}}} {end}',
        r'\midrule',
        rf'\multicolumn{{5}}{{@{{}}l}}{{\textbf{{B. Retained order-book evidence for the later events}}}} {end}',
    ])
    possible_tokens = 2 * cohorts[1]['conditions']
    entries = {
        f'Native tokens with a retained valid ladder, of {possible_tokens}': execution['tokens_with_later_retained_valid_ladder'],
        'Retained valid ladders': execution['later_valid_ladders'],
        'Paired book times checked for dated terms': execution['later_paired_coordinates_reviewed'],
        'Paired book times with admissible dated terms': execution['later_admitted_term_coordinates'],
    }
    rows.extend(rf'\multicolumn{{4}}{{@{{}}l}}{{{label}}} & {value:,} {end}' for label, value in entries.items())
    rows.extend([
        r'\bottomrule',
        r'\end{tabular}',
        r'\par\medskip',
        r'\begin{minipage}{0.98\linewidth}\footnotesize',
        r'Notes. The earlier events run from 29 April through 12 May 2026 (ET). The later events run from 21 through 24 November 2026 (ET).',
        r'At each endpoint, the latest timestamp strictly before the nominal BTC minute close is eligible if its age is within the stated limit.',
        r'Newer means the ending timestamp differs from the starting timestamp. Reused means the same timestamp was carried forward.',
        r'Intervals overlap. Early trade timestamps use on-chain seconds. Later timestamps use archive receipt milliseconds and can represent either native outcome token.',
        r'The data audit records the TimeSeventeen Polymarket-v2, PendulumFlow V3.1 and Binance Vision revisions used here.',
        r'AI-assisted table formatting for student review. The table contains no strategy-performance estimates.',
        r'\end{minipage}',
        r'\end{table}',
    ])
    return ('\n'.join(rows) + '\n').encode()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=TABLE)
    parser.add_argument('--verify', action='store_true')
    args = parser.parse_args()
    artifact = table_bytes()
    if args.verify:
        require(args.output.read_bytes() == artifact, 'Table does not reproduce from the pinned receipts')
    else:
        with args.output.open('xb') as stream:
            stream.write(artifact)
    print(digest(artifact))
