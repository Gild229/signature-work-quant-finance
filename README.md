# Weekly Bitcoin Return Forecasting: Evaluating Kalman Updating and Diagnosing Language-Model Forecasts

Yanzhen Liu, Duke Kunshan University

Signature Work manuscript, 10 December 2026, Rev09

[Rev09 manuscript (PDF)](paper/report.pdf) · [Rev09 LaTeX source](paper/report.tex) · [Frozen protocol](frozen/configs/btc_weekly_holdout_protocol_v1.json) · [Historical scores](paper/formal_score.json)

The benchmark predicts the Monday-open to Sunday-close return of a complete UTC week on Binance BTCUSDT spot. The manuscript compares six statistical methods and five local language models on 104 development weeks and a separate, protocol-locked historical calendar of 90 weeks. On those 90 weeks, Kalman and fixed OLS have RMSEs of 614.82 and 573.67 basis points. The mean paired difference in squared forecast error (Kalman minus fixed OLS) is 48,912.98 squared basis points, with a nominal 95% interval of 3,873.58 to 93,678.72. The 520 prompt-control calls use development weeks. The 450 formal model calls use the historical evaluation calendar.

## Installation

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

### Rebuild historical scores and exhibits

```sh
python reproduce.py --output runs/rebuild
```

This CPU command uses the recorded forecasts and outcomes in the checkout. It writes `score.json` and the historical tables and figures under `runs/rebuild`. Use a new output directory for each run. With the pinned reference environment, `cmp paper/formal_score.json runs/rebuild/score.json` checks byte-for-byte agreement.

To compile the supplied LaTeX with Tectonic and the bundled exhibits:

```sh
mkdir -p runs/latex
(cd paper && tectonic --outdir ../runs/latex report.tex)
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

### Replay the 104-week development benchmark

```sh
python frozen/run_benchmark.py replay --run-dir runs/development
python frozen/run_benchmark.py split-sensitivity \
  --weekly-csv runs/development/weekly.csv \
  --output runs/development/split_sensitivity.json
```

The launcher obtains and checksum-verifies 84 monthly Binance Vision files, then recomputes the statistical forecasts and scores the archived LLM forecasts. Supply `--processed-dir /path/to/processed` to reuse a local cache. The split analysis includes the 52 common 2024 target weeks. [Development data and schema](frozen/data/README.md) · [Archived forecast format](frozen/results/README.md)

### Rebuild from archived source records

The companion evidence archive `SW_Weekly_Final_Draft_2026-12-10.zip` contains the historical input ZIPs, calibration files, original model requests and responses, and feature and update audits. It also preserves the manuscript snapshot from release `2026-12-10-final-delta-r1` and the corresponding `RELEASE.json` and `SHA256SUMS.txt`. Set `BUNDLE` to an absolute path to the extracted archive root, using a working copy for commands that generate files.

```sh
python code/run_weekly.py --bundle "$BUNDLE" --run-dir runs/formal
cmp paper/ledger.json runs/formal/ledger.json
cmp paper/formal_score.json runs/formal/score.json
python code/build_control_exhibits.py --run-dir "$BUNDLE" --output-dir runs/controls
python -I -B code/verify_run.py --run-dir "$BUNDLE" --output runs/verification.json
```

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

| Path | Contents |
| --- | --- |
| [`reproduce.py`](reproduce.py) | Score the archived historical forecasts and rebuild the main tables and figures |
| [`code/run_weekly.py`](code/run_weekly.py) | Recompute historical statistical forecasts and score all methods |
| [`code/run_llm.py`](code/run_llm.py) | Run the five local checkpoints and the DeepSeek prompt controls |
| [`code/prepare_inputs.py`](code/prepare_inputs.py) | Rebuild the historical feature packets and normalized daily inputs |
| [`frozen/`](frozen/) | Original Kalman kernel, statistical baselines, scorer, prompt configuration, and development replay |
| [`paper/`](paper/) | Manuscript, exhibits and numerical records used to regenerate the results |

## Manuscript and evidence versions

Rev09 incorporates the author's edits to the related work, forecast methods, evaluation design, historical execution chronology, discussion, and reproducibility appendix. Its tables and figures use the frozen evaluation and archived forecasts described above.

| File | SHA-256 |
| --- | --- |
| [Rev09 PDF](paper/report.pdf) | `a540530344821c514aedeaac95a1360b4a207abdf8029adc8f8e1a01b9058727` |
| [Rev09 LaTeX source](paper/report.tex) | `03106d14db0522f0a6f08fcbc4a3a8246c03d565b2007132b6a17be2db89bfcb` |
| Companion evidence archive, release `2026-12-10-final-delta-r1` | `bb4c9774824eedd2545f22dcf8191be473c6eca1fdf2d032ce8ec7efbfa750fd` |

## Data attribution

Market data attribution belongs to Binance Vision. Scoring records and aggregate outputs derived from those inputs are provided for noncommercial academic use under the source terms. [Binance Vision dataset terms](https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md) · [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)

## Citation

```bibtex
@unpublished{liu2026weeklybitcoin,
  author = {Liu, Yanzhen},
  title  = {Weekly {Bitcoin} Return Forecasting: Evaluating {Kalman} Updating
            and Diagnosing Language-Model Forecasts},
  year   = {2026},
  note   = {Signature Work manuscript, Duke Kunshan University, 10 December draft, revision 9},
  url    = {https://github.com/Gild229/signature-work-quant-finance}
}
```
