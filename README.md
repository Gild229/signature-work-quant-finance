# Weekly Bitcoin Return Forecasting: Evaluating Kalman Updating and Diagnosing Language-Model Forecasts

Yanzhen Liu, Duke Kunshan University

[Final manuscript](paper/report.pdf) · [LaTeX source](paper/report.tex) · [Frozen protocol](frozen/configs/btc_weekly_holdout_protocol_v1.json) · [Historical scores](paper/formal_score.json)

The benchmark predicts the Monday-open to Sunday-close return of a complete UTC week on Binance BTCUSDT spot. The final draft compares six statistical methods and five local language models on 104 development weeks and a separate, protocol-locked historical calendar of 90 weeks. On those 90 weeks, Kalman and fixed OLS have RMSEs of 614.82 and 573.67 basis points. The mean paired difference in squared forecast error (Kalman minus fixed OLS) is 48,912.98 squared basis points, with a nominal 95% interval of 3,873.58 to 93,678.72. The 520 prompt-control calls use development weeks. The 450 formal model calls use the historical evaluation calendar.

## Start here

Use Python 3.13.1 for the reference numerical replay.

```sh
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -r frozen/requirements.txt
python frozen/run_benchmark.py preflight
```

The preflight checks the 90-week calendar and the 18 file hashes fixed in the protocol.

## Rebuild historical scores and exhibits

The [scoring ledger](paper/ledger.json) contains 90 weekly outcomes and 990 method–week forecast statuses and values. [Attempt flags](paper/execution_attempts.jsonl) record the method, target week, and attempted status for each position. These exports support scoring and exhibit generation on CPU.

```sh
mkdir -p runs/rebuild/development
cp paper/ledger.json runs/rebuild/
cp paper/execution_attempts.jsonl runs/rebuild/execution.jsonl
cp paper/development_scores.json runs/rebuild/development/paper_results.json
cp frozen/results/archived_predictions.csv runs/rebuild/development/
python -I -B frozen/code/224_score_btc_weekly_holdout.py \
  --protocol frozen/configs/btc_weekly_holdout_protocol_v1.json \
  --ledger runs/rebuild/ledger.json --output runs/rebuild/score.json
cmp paper/formal_score.json runs/rebuild/score.json
python -m pip install reportlab==4.4.9
python code/build_exhibits.py --run-dir runs/rebuild
```

The regenerated scores, tables and two figures are under `runs/rebuild`. Run `mkdir -p runs/latex && (cd paper && tectonic --outdir ../runs/latex report.tex)` to compile the supplied manuscript using its bundled exhibits.

## Replay the 104-week development benchmark

```sh
python frozen/run_benchmark.py replay --run-dir runs/development
python -I -B frozen/code/226_btc_weekly_split_sensitivity.py \
  --weekly-csv runs/development/weekly.csv \
  --output runs/development/split_sensitivity.json
```

The launcher obtains and checksum-verifies 84 monthly Binance Vision files, then recomputes the statistical forecasts and scores the archived LLM forecasts. Supply `--processed-dir /path/to/processed` to reuse a local cache. The split analysis includes the 52 common 2024 target weeks. The development receipt also records two earlier strategy prototype scripts. The public replay checks the source identities for the forecast benchmark and accepts an archive with those prototype scripts omitted. [Development data and schema](frozen/data/README.md) · [Archived forecast format](frozen/results/README.md)

## Rebuild from archived source records

The companion evidence archive `SW_Weekly_Final_Draft_2026-12-10.zip` contains the historical input ZIPs, calibration files, original model requests and responses, and feature and update audits. Set `BUNDLE` to an absolute path to the extracted archive root, using a working copy for commands that generate files.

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
  --frozen-root "$PWD/frozen" --development "$BUNDLE/development/original" \
  --engine-assets "$ENGINE_ASSETS" --expanded-assets "$EXPANDED_ASSETS"
python code/run_llm.py controls --delivery runs/fresh \
  --frozen-root "$PWD/frozen" --development "$BUNDLE/development/original" \
  --engine-assets "$ENGINE_ASSETS" --expanded-assets "$EXPANDED_ASSETS"
```

These runs make new local model calls. Compare their outputs with the archived forecasts, since identical requests and pinned model assets can produce different outputs. The full evidence archive contains the original response bodies. Model weights are obtained separately.

| Path | Contents |
| --- | --- |
| [`code/`](code/) | Historical market inputs, weekly replay, local inference, scoring exhibits and provenance checks |
| [`frozen/`](frozen/) | Original Kalman kernel, statistical baselines, scorer, prompt configuration, and development replay |
| [`paper/`](paper/) | Manuscript, exhibits and numerical records used to regenerate the results |

Final manuscript PDF SHA-256 `801c19361d3aad9f3ed254714b730f1913c338350094f36d2c5eb0cacb7f55a9`. Companion archive SHA-256 `bb4c9774824eedd2545f22dcf8191be473c6eca1fdf2d032ce8ec7efbfa750fd`.

Market data attribution belongs to Binance Vision. Scoring records and aggregate outputs derived from those inputs are provided for noncommercial academic use under the source terms. [Binance Vision dataset terms](https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md) · [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)
