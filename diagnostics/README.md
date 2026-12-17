# Section 8. Additional diagnostic analyses

The five post hoc tables use archived predictions. They leave the original forecast ledger, calibration sample and historical scoring protocol unchanged. Forecasts, realized returns, RMSE and MAE are in basis points (bp). Loss differences are in squared bp.

## Rebuild from the two weekly extracts

Run from the repository root with Python 3.8 or newer. These two commands require only the standard library.

```sh
python diagnostics/reproduce.py
python diagnostics/reproduce.py --check
```

The first command prints Tables 10–14. The second checks both input digests, calendars and finite values, then compares the regenerated display with [tables.md](tables.md). The expected message is `All five tables match.` The script does not fit models or make network requests.

## Data provenance

[Development](development.csv) contains 104 consecutive Mondays from 2 January 2023 to 23 December 2024. The original model forecasts come from [archived_predictions.csv](../frozen/results/archived_predictions.csv). The separate C-BASE and four interventions come from [control_predictions.csv](../paper/verification/control_predictions.csv). Outcomes were reconstructed from 24 checksum-verified monthly Binance Vision BTCUSDT spot archives for 2023 and 2024. For each week, the target in bp is 10,000 times the ratio of Sunday close to Monday open minus 10,000, using UTC day boundaries.

[Historical evaluation](historical.csv) contains 90 consecutive Mondays from 6 January 2025 to 21 September 2026. The [scoring ledger](../paper/ledger.json) supplies the historical forecasts and outcomes. Decimal returns are multiplied by 10,000. The training mean is the original 257-week calibration mean in both extracts. The two columns whose names contain `loss_minus` record squared-error differences. The calculations use the forecasts and outcomes directly and round the displayed results.

## Reading the rows

- Table 10 compares forecasts for the same week. An adjustment equals the Kalman forecast minus its OLS comparator. A positive product of that adjustment and the realized return minus the comparator indicates movement toward the outcome. An overshoot in the table also requires a larger absolute error. The reported forecast standard deviations use the population denominator.
- Table 11 uses every calendar week in each period. Values of +304 and +56 bp correspond to the first and final labels of the unchanged prompt.
- Table 12 uses C-BASE to group weeks. The first-seven reversal leaves the last example fixed. The query transformation reverses all three feature signs. Each column counts changes relative to C-BASE.
- Table 13 uses the original DeepSeek benchmark, which differs from C-BASE on two development dates. Counts refer to departures from +56 bp. RMSE and MAE cover the entire respective calendar.
- Table 14 omits each historical week separately and rescores the other 89 observations without refitting. Only omissions that reverse the full-sample ranking appear.

## Editable vector figures

The [SVG exporter](editable_figures.py) passes the original ledger, status records, score and output frequencies to the plotting functions in [build_exhibits.py](../code/build_exhibits.py). It preserves editable text, geometric shapes and lines. The PDF figures remain the rendering reference. Run the following after installing the project dependencies.

```sh
python diagnostics/editable_figures.py --output runs/svg
```

Expected outputs are [Figure 1](H1_weekly_and_cumulative_loss.svg) and [Figure 2](H2_status_and_output_distribution.svg). The figures use ReportLab 4.4.9 font metrics. Local font substitution can change text spacing.

Market data are credited to Binance Vision. The weekly extracts are derived from the original daily bars for noncommercial academic research. See the [Binance Vision dataset terms](https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md) and [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/).
