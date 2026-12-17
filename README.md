# Weekly Bitcoin Return Forecasting: Evaluating Kalman Updating and Diagnosing Language-Model Forecasts

Anonymous review copy · 18 December 2026

[Anonymous LaTeX source](paper/report.tex) · [Section 8 calculations](diagnostics/README.md) · [Frozen protocol](frozen/configs/btc_weekly_holdout_protocol_v1.json) · [Historical scores](paper/formal_score.json)

The benchmark predicts the Monday-open to Sunday-close return of a complete UTC week on Binance BTCUSDT spot. The manuscript compares six statistical methods and five local language models on 104 development weeks and a separate, protocol-locked historical calendar of 90 weeks. On those 90 weeks, Kalman and fixed OLS have RMSEs of 614.82 and 573.67 basis points. The mean paired difference in squared forecast error (Kalman minus fixed OLS) is 48,912.98 squared basis points, with a nominal 95% interval of 3,873.58 to 93,678.72. The 520 prompt-control calls use development weeks. The 450 formal model calls use the historical evaluation calendar.

## Reproduce the results

The paper contains 23 tables and two figures. Section 8 examines the direction and size of forecast adjustments, compares forecasts with constants, and measures how individual weeks affect the error ranking. These five post hoc analyses use the [saved weekly forecasts and outcomes](diagnostics/README.md).

### Commands and expected results

Run from the repository root. The Section 8 calculations use the Python standard library. Install the pinned requirements below for the full historical rebuild and vector exports.

```sh
python diagnostics/reproduce.py --check
python diagnostics/reproduce.py
python frozen/run_benchmark.py preflight
python scripts/verify_btc_weekly_manuscript.py --tex paper/report.tex
python scripts/recompute_btc_weekly_intervals.py --results paper/verification/historical_intervals.json
python reproduce.py --output runs/review
python diagnostics/editable_figures.py --output runs/svg
```

The first two commands check and print [Tables 10–14](diagnostics/tables.md). Preflight checks the calendar and frozen file hashes. The manuscript verifier compares the 23 tables and two figures with the saved records. The interval script checks the six historical intervals against an independent calculation. The final two commands rebuild scores, exhibits and editable SVGs. Use a new directory for each score rebuild. Compare parsed JSON values on systems that use different line endings.

### Table and figure map

The inputs below use these paths. [Development results](paper/development_scores.json) contain the archived replay scores. [Evidence](paper/verification/evidence.json) holds the original model metadata, inference comparisons, statistical sensitivity results, control summaries and run records. [Ledger](paper/ledger.json), [attempts](paper/execution_attempts.jsonl) and [historical scores](paper/formal_score.json) cover 90 weeks. The [table functions](scripts/verify_btc_weekly_manuscript.py) read these records with `development_tables` and `historical_tables`. Some entries verify saved summaries rather than repeating the original runs.

| Item | Input records | Source and expected result |
| --- | --- | --- |
| Table 1 | Development results and evidence, `llm_revision` | Table functions, `weekly-main`. Baselines and model errors on 104 weeks. |
| Table 2 | Development results and evidence, `archive_common_numeric_support` | Table functions, `deepseek`. Coverage on 104 weeks, errors on 11 common weeks. |
| Table 3 | Evidence, `existing_calibration_origin_sensitivity` | [Split script](frozen/code/226_btc_weekly_split_sensitivity.py), `btc-split-sensitivity`. Three origins, 52 shared targets. |
| Table 4 | Ledger, attempts and historical scores | [Exhibit builder](code/build_exhibits.py), `H1_execution_coverage.tex`. 990 scheduled forecasts. |
| Table 5 | Ledger and frozen protocol | [Independent interval calculation](scripts/recompute_btc_weekly_intervals.py), `hist-paired`. Two contrasts with blocks of 2, 4 and 8 weeks. |
| Table 6 | Ledger and historical scores | Exhibit builder, `H3_paired.tex`. Eleven methods on 90 weeks. |
| Table 7 | Ledger and demonstration labels | Exhibit builder, `H4_llm_output_diagnostics.tex`. Five distributions. |
| Table 8 | [Controls](paper/verification/control_predictions.csv) and evidence, `conditions` | [Control builder](code/build_control_exhibits.py), `prompt_controls.tex`. Five sessions of 104 weeks. |
| Table 9 | Same controls and development returns | Control builder, `prompt_controls_accuracy.tex`. Error by intervention. |
| Table 10 | [Historical extract](diagnostics/historical.csv) | [Diagnostic script](diagnostics/reproduce.py), `adjustment_counts`. Counts against each OLS forecast. |
| Table 11 | [Development extract](diagnostics/development.csv) and historical extract | Diagnostic script, `levels`. Return distribution and constant benchmarks. |
| Table 12 | Development extract, separate control sessions | Diagnostic script, `prompt_changes`. Groups of 95 and 9 weeks. |
| Table 13 | Both extracts, original DeepSeek forecasts | Diagnostic script, `deviations`. Nine and eleven departures from +56 bp. |
| Table 14 | Historical extract, original DeepSeek forecasts | Diagnostic script, `reversals`. Two single-week omissions reverse the ranking. |
| Table 15 | Evidence, `models`, and [model catalog](frozen/configs/btc_expanded_validation_v1.json) | Table functions, `weights`. Five checkpoint revisions, card licenses and recorded runtimes. |
| Table 16 | Development results and historical scores | Exhibit builder, `H5_development_comparison.tex`. Matched errors by period. |
| Table 17 | [Archived predictions](frozen/results/archived_predictions.csv) and ledger | Exhibit builder, `H5_development_concentration.tex`. Distinct values and mode shares. |
| Table 18 | Evidence, `training_only_sensitivity` | Table functions, `q-sensitivity`. Four variance ratios and two OLS controls on 52 earlier targets. |
| Table 19 | Evidence, `statistical_revision.bootstrap` | Table functions, `block-sensitivity`. Saved development intervals for both comparators. |
| Table 20 | Archived predictions and evidence, `comparison_by_variant` | Table functions, `llm-concentration`. Nine configurations. |
| Table 21 | Evidence, `llm_revision.changes` | Table functions, `fresh-mismatch`. Five changed accepted forecasts. |
| Table 22 | Evidence, `runs` | [Lineage builder](code/build_final_lineage.py), `deepseek_run_lineage.tex`. Four unchanged-prompt sessions. |
| Table 23 | [Timing record](paper/control_receipt_timing.json), `per_condition` | Lineage builder, `control_receipt_timing.tex`. Five control windows. |
| Figure 1 | Ledger and historical primary comparison | Exhibit builder, `loss_figure`. [Weekly and cumulative loss](diagnostics/H1_weekly_and_cumulative_loss.svg). |
| Figure 2 | Ledger, attempts and [output frequencies](paper/exhibits/H4_llm_output_diagnostics.json) | Exhibit builder, `state_figure`. [Status and accepted outputs](diagnostics/H2_status_and_output_distribution.svg). |

The archived scores use Python 3.13.1, NumPy 2.5.4 and pandas 3.1.1. The figures use ReportLab 4.4.9. Both periods use 4,000 circular moving-block draws with seed 20261208. The four-week block is prespecified. The two- and eight-week blocks are sensitivity analyses. The weekly inference code uses seed 17, temperature 0 and a 32-token limit. The [weekly configuration](frozen/configs/btc_weekly_development_v1.json) sets the eight examples and process-to-observation variance ratio of 0.0125.

[Binance Vision](data/README.md) provides the daily market data. The development calendar uses 84 monthly files from 2018–2024. Historical preparation uses December 2024 through September 2026. Model-card licenses for the pinned GGUF files are Apache-2.0 for SmolLM3, DeepSeek, Qwen2.5 and SmolLM2 and MIT for Phi-3. The upstream DeepSeek distillation card lists MIT separately. The [llama.cpp engine](https://github.com/ggml-org/llama.cpp/blob/master/LICENSE) uses the MIT license. Model weights are obtained separately. No blanket open-source license for the original project code is asserted here.

The code rebuilds scores from saved numerical outputs. To inspect original HTTP responses or repeat the raw control and lineage builds, request the separate evidence archive from the manuscript author through the review coordinator, subject to access and redistribution terms. It is not included in this checkout. No fresh model inference is needed for the commands above.

## Installation

Python uses the PSF license. The pinned dependencies are NumPy 2.5.4 (BSD-3-Clause and bundled component notices), pandas 3.1.1 (BSD-3-Clause), certifi 2026.10.23 (MPL-2.0) and ReportLab 4.4.9 (BSD).

Use Python 3.13.1 for the reference numerical replay. Run the commands from the repository root.

```sh
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

The preflight checks the 90-week calendar and 18 frozen file hashes. It runs without market inputs, model weights, GPU access, or an API key.

```sh
python frozen/run_benchmark.py preflight
```

The launcher removes the descriptive source headers in a temporary copy before checking the original source hashes and running the pinned development code.

## Data

The source is Binance Vision BTCUSDT spot daily bars. The [data guide](data/README.md) gives source months, data access terms, the UTC cutoff, and a worked row from the public ledger. The [development data guide](frozen/data/README.md) describes the source archive layout and daily CSV columns.

The [scoring ledger](paper/ledger.json) and [attempt flags](paper/execution_attempts.jsonl) provide the 90 historical outcomes and 990 method–week statuses used for scoring. The separately distributed evidence archive contains raw market inputs and model responses.

## Running

### Check the manuscript after editing

Run these checks after editing `paper/report.tex` or its exhibits. The first command checks 23 tables (14 inline and 9 external), both figures, six historical intervals, selected numerical claims and the exact text of Section 9.1. It reports sentence lengths for reference. The second runs 45 tests, including a change to one cell in each table to confirm that the verifier catches it.

```sh
python3 scripts/verify_btc_weekly_manuscript.py --tex paper/report.tex
python3 -m unittest -v tests/test_verify_btc_weekly_manuscript.py
```

The [verification data](paper/verification/) include the limits section digest, table labels, figure hashes, selected audit fields, 520 weekly control predictions and the recorded intervals. Both commands run offline after installation.

### Rebuild historical scores and exhibits

```sh
python reproduce.py --output runs/rebuild
```

This CPU command uses the recorded forecasts and outcomes in the checkout. It writes `score.json` and the historical tables and figures under `runs/rebuild`. Use a new output directory for each run. With the pinned reference environment, `cmp paper/formal_score.json runs/rebuild/score.json` checks byte-for-byte agreement.

Build the PDF from the LaTeX source and bundled exhibits with Tectonic 0.17.0 (build 20260731). The fixed build timestamp is 18 December 2026 at 00:00 UTC.

```sh
mkdir -p runs/latex
(cd paper && SOURCE_DATE_EPOCH=1797552000 tectonic --outdir ../runs/latex report.tex)
```

### Historical block-length sensitivity

The historical protocol specified a four-week circular moving-block bootstrap. A subsequent sensitivity check repeated the calculation with two- and eight-week blocks, keeping the same 90 paired weeks, 4,000 draws and seed 20261208. The table gives the mean weekly squared-error difference (Kalman minus OLS) and nominal 95% percentile intervals in squared basis points.

| OLS reference | Mean difference | 2-week interval | 4-week interval | 8-week interval |
| --- | ---: | ---: | ---: | ---: |
| Fixed OLS | 48,912.98 | [2,804.02, 96,888.87] | [3,873.58, 93,678.72] | [8,793.82, 89,815.07] |
| Expanding OLS | 43,721.78 | [688.24, 91,239.00] | [3,802.74, 86,625.57] | [9,868.71, 78,660.96] |

All six intervals lie above zero, favoring the OLS reference on these weeks. Run the frozen scoring functions on the public ledger to print the full-precision results as CSV.

```sh
python code/historical_block_sensitivity.py
```

The independent check recomputes all six intervals directly from the ledger without importing the frozen scorer.

```sh
python3 scripts/recompute_btc_weekly_intervals.py
```

### Replay the 104-week development benchmark

```sh
python frozen/run_benchmark.py replay --run-dir runs/development
python frozen/run_benchmark.py split-sensitivity \
  --weekly-csv runs/development/weekly.csv \
  --output runs/development/split_sensitivity.json
```

The launcher obtains and checksum-verifies 84 monthly Binance Vision files, then recomputes the statistical forecasts and scores the archived LLM forecasts. Supply `--processed-dir /path/to/processed` to reuse a local cache. The split analysis includes the 52 common 2024 target weeks. [Development data and schema](frozen/data/README.md) · [Archived forecast format](frozen/results/README.md)

### Rebuild from archived source records

The separate evidence archive `SW_Weekly_Final_Draft_2026-12-10.zip` contains the historical market inputs, calibration files, model requests and responses, and feature and update audits. Use its `SHA256SUMS.txt` to verify the extracted files. Set `BUNDLE` to the absolute path of the extracted archive root and write new outputs to a working directory.

```sh
python code/run_weekly.py --bundle "$BUNDLE" --run-dir runs/formal
cmp paper/ledger.json runs/formal/ledger.json
cmp paper/formal_score.json runs/formal/score.json
python code/build_control_exhibits.py --run-dir "$BUNDLE" --output-dir runs/controls
python -I -B code/verify_run.py --run-dir "$BUNDLE" --output runs/verification.json
```

For Tables 22 and 23, run the following from the repository root with a fresh, writable copy of the extracted evidence archive. Keep the verified original intact. The builder writes two JSON records to the copy's `revision/` directory and two LaTeX tables to its `exhibits/` directory.

```sh
WORKDIR=$(mktemp -d)
cp -R "$BUNDLE" "$WORKDIR/evidence"
python -B code/build_final_lineage.py --bundle "$WORKDIR/evidence"
cmp "$WORKDIR/evidence/exhibits/deepseek_run_lineage.tex" paper/exhibits/deepseek_run_lineage.tex
cmp "$WORKDIR/evidence/exhibits/control_receipt_timing.tex" paper/exhibits/control_receipt_timing.tex
```

The builder verifies 416 first calls across four original-prompt sessions and reconstructs 520 control requests from retained records. Both comparisons should exit successfully without printing a difference. No inference is required.

This historical replay recomputes the Kalman and baseline forecasts, aligns previously recorded LLM outputs with each target week, and scores those forecasts. [Source-bar rebuild](data/README.md) · [Output frequencies](paper/exhibits/H4_llm_output_diagnostics.json) · [Control timing](paper/control_receipt_timing.json)

### Fresh local inference

The archive's `frozen/README.md` lists the exact GGUF revisions and filenames. Retrieve the pinned [llama.cpp b12721 macOS arm64 build](https://github.com/ggml-org/llama.cpp/releases/download/b12721/llama-b12721-bin-macos-arm64.tar.gz). Set `ENGINE_ASSETS` to the directory containing the compressed engine and SmolLM3 GGUF. Set `EXPANDED_ASSETS` to the directory containing the other four GGUFs.

```sh
mkdir -p runs/fresh
ln -s "$BUNDLE/data" runs/fresh/data
python code/run_llm.py formal --delivery runs/fresh \
  --frozen-root "$BUNDLE/frozen" --development "$BUNDLE/development/original" \
  --engine-assets "$ENGINE_ASSETS" --expanded-assets "$EXPANDED_ASSETS"
python code/run_llm.py controls --delivery runs/fresh \
  --frozen-root "$BUNDLE/frozen" --development "$BUNDLE/development/original" \
  --engine-assets "$ENGINE_ASSETS" --expanded-assets "$EXPANDED_ASSETS"
```

These runs make new local model calls. Compare their outputs with the archived forecasts, since identical requests and pinned model assets can produce different outputs. The full evidence archive contains the original response bodies. Model weights are obtained separately.

## Code map

| Path or command | Contents |
| --- | --- |
| [`reproduce.py`](reproduce.py) | Score the archived historical forecasts and rebuild the main tables and figures |
| [`python3 scripts/verify_btc_weekly_manuscript.py --tex paper/report.tex`](scripts/verify_btc_weekly_manuscript.py) | Check the manuscript and exhibits against the archived evidence |
| [`python3 scripts/recompute_btc_weekly_intervals.py`](scripts/recompute_btc_weekly_intervals.py) | Independently compute the six historical bootstrap intervals |
| [`python3 -m unittest -v tests/test_verify_btc_weekly_manuscript.py`](tests/test_verify_btc_weekly_manuscript.py) | Test the guard with edits to temporary copies |
| [`code/run_weekly.py`](code/run_weekly.py) | Recompute historical statistical forecasts and score all methods |
| [`code/run_llm.py`](code/run_llm.py) | Run the five local checkpoints and the DeepSeek prompt controls |
| [`code/prepare_inputs.py`](code/prepare_inputs.py) | Rebuild the historical feature packets and normalized daily inputs |
| [`frozen/`](frozen/) | Original Kalman kernel, statistical baselines, scorer, prompt configuration, and development replay |
| [`paper/`](paper/) | Manuscript, exhibits and numerical records used to regenerate the results |

## Anonymous source

The anonymous [LaTeX source](paper/report.tex) has SHA-256 `b0e7f1ed74a07f60350defe736b8b0ccf8c75e2d2e157abd87a2db93b07f090b`. The two original figure PDFs and their editable SVG counterparts are included. The manuscript PDF carrying author metadata is excluded. The benchmark scripts, configurations, data, result records and exhibits are unchanged.

## Data attribution

Market data attribution belongs to Binance Vision. Scoring records and aggregate outputs derived from those inputs are provided for noncommercial academic use under the source terms. [Binance Vision dataset terms](https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md) · [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)
