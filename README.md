# Quant Finance: Kalman Filter and Time series based Price-Volume Model

Yanzhen Liu · Duke Kunshan University 

This repository reproduces the first-draft experiments on Binance BTCUSDT spot. Each method predicts the next complete UTC week's Monday-open to Sunday-close return. The completed retrospective development benchmark uses 257 initial training weeks and 104 validation weeks starting 2 January 2023 through 23 December 2024. The 90-week formal historical evaluation has a locked protocol and remains pending.

## Installation

Use Python 3.13. The reference run used Python 3.13.1.

```bash
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Check the formal calendar and pinned research files without loading market data or invoking models.

```bash
python run_benchmark.py preflight
```

## Data

The benchmark needs 84 Binance Vision monthly BTCUSDT spot daily files, from January 2018 through December 2024. The launcher downloads those months, verifies the publisher's ZIP checksums and rebuilds the weekly inputs. It caches the public data inside the chosen run directory. Use the optional `--processed-dir` argument to reuse an existing directory of monthly processed files. See [data format, sources and terms](data/README.md).

## Running

### Recompute the draft tables

```bash
python run_benchmark.py replay --run-dir runs/paper
```

This uses the released numeric predictions and recomputes the statistical forecasts and scores. It runs on CPU and needs no model weights or API key. The first run downloads the monthly market files. To run offline with source files already prepared:

```bash
python run_benchmark.py replay --run-dir runs/paper-cached \
  --processed-dir /path/to/processed
```

The output `paper_results.json` reports the 104-week main benchmark, the DeepSeek order diagnostic and the four prompt variants on their 11 common weeks. See [archived forecast format and provenance](results/README.md).

### Development results

| Forecast | RMSE (bp) |
| --- | ---: |
| Expanding historical mean | 712.11 |
| Fixed OLS | 722.61 |
| Online Kalman | 763.20 |
| DeepSeek-R1-Distill-Qwen-1.5B | 725.18 |

All four rows use the same 104 development weeks. The draft and archived replay give the full table, paired errors and DeepSeek coverage.

### Chronological split sensitivity

Three calendar cutoffs re-estimate the feature scaler and statistical models from the labels available at the respective starting time. The common comparison scores each fit on the same 52 target weeks of 2024. The report also shows each fit's full eligible development period and paired loss differences against fixed and expanding OLS.

```bash
python -I -B code/226_btc_weekly_split_sensitivity.py \
  --weekly-csv runs/paper/weekly.csv \
  --output runs/paper/split_sensitivity.json
```

The inputs come from the archived development replay above. The statistical analysis uses the [recorded split specification](configs/btc_weekly_split_sensitivity_v1.json) and the original weekly forecast methods. The five LLM comparisons remain in the original development benchmark. [Aggregate results](evidence/restart_20261009/btc_weekly_time_split_robustness_20261209/statistical.json)

### Generate fresh model forecasts

The reference inference configuration uses Apple Silicon with Metal, five pinned GGUF checkpoints and [llama.cpp b12721 for macOS arm64](https://github.com/ggml-org/llama.cpp/releases/download/b12721/llama-b12721-bin-macos-arm64.tar.gz). Download the listed files at their pinned revisions. Put the five GGUFs in one directory and leave the engine archive compressed.

| Model | Pinned files |
| --- | --- |
| SmolLM3-3B | [SmolLM3-Q4_K_M.gguf](https://huggingface.co/ggml-org/SmolLM3-3B-GGUF/resolve/4965cb60b150737b68a0408c36aeefb65078f894/SmolLM3-Q4_K_M.gguf) |
| DeepSeek-R1-Distill-Qwen-1.5B | [DeepSeek-R1-Distill-Qwen-1.5B-Q4_K_M.gguf](https://huggingface.co/unsloth/DeepSeek-R1-Distill-Qwen-1.5B-GGUF/resolve/3cb4d15544a2a5e07439592b9a0965b6445fbd34/DeepSeek-R1-Distill-Qwen-1.5B-Q4_K_M.gguf) |
| Qwen2.5-1.5B-Instruct | [qwen2.5-1.5b-instruct-q4_k_m.gguf](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/91cad51170dc346986eccefdc2dd33a9da36ead9/qwen2.5-1.5b-instruct-q4_k_m.gguf) |
| SmolLM2-1.7B-Instruct | [smollm2-1.7b-instruct-q4_k_m.gguf](https://huggingface.co/HuggingFaceTB/SmolLM2-1.7B-Instruct-GGUF/resolve/2d4a76a30b4af41ecd395c35725ac11688d4cfe4/smollm2-1.7b-instruct-q4_k_m.gguf) |
| Phi-3 Mini 4K Instruct | [Phi-3-mini-4k-instruct-q4.gguf](https://huggingface.co/microsoft/Phi-3-mini-4k-instruct-gguf/resolve/a64113399c2f6b8ad3e11c394733a2ddadaa7f33/Phi-3-mini-4k-instruct-q4.gguf) |

```bash
python run_benchmark.py infer --run-dir runs/fresh \
  --processed-dir runs/paper/market/data/processed \
  --assets-dir /path/to/gguf --engine-assets-dir /path/to/engine \
  --ablations
```

For a fresh market download, omit `--processed-dir`. Omit `--ablations` to run just the five main models and the DeepSeek order diagnostic. The runner verifies asset hashes and writes `metrics.csv`, `summary.json`, the independent audit and the actual model logs under the chosen run directory. The archived replay is the reference for reproducing the exact numbers in the draft. Fresh inference is separately recorded.

Submission verification rebuilt the 84 public monthly inputs and reproduced both draft tables from a clean checkout. A fresh Apple Silicon inference run matched 931 of 936 archived status-and-prediction records. All five differences came from DeepSeek configurations. [Verification details](results/README.md)

### Reproduce the weekly strategy prototype

The two proposed strategies map a weighted combination of the common features to long or flat targets. These outputs are signals and holding periods. The prototype has no order execution or fee-adjusted performance.

```bash
python -I -B code/218_btc_weekly_agent_strategy.py propose \
  --model deepseek_r1_distill_qwen_1_5b --catalog configs/btc_expanded_validation_v1.json \
  --assets-dir /path/to/gguf --engine-assets-dir /path/to/engine \
  --output runs/agent_proposal
python -I -B code/218_btc_weekly_agent_strategy.py replay \
  --base runs/paper/base.json --proposal-dir runs/agent_proposal --output runs/agent_signals
```

Repeat in new output folders with `--model smollm3_few_shot` for the other proposal.

## Code map

| Path | Purpose |
| --- | --- |
| [run_benchmark.py](run_benchmark.py) | Prepare data, replay the tables, run fresh inference and verify the locked protocol. |
| [code/](code/) | Monthly ingestion, weekly benchmark, model wrappers, DeepSeek diagnostics and scoring. |
| [src/user_kalman_kernel.py](src/user_kalman_kernel.py) | Kalman state prediction and measurement update. |
| [configs/](configs/) | Forecast definition, model revisions, template and frozen protocol. |
| [data/](data/) | Data sourcing and field documentation. |
| [results/](results/) | Numeric forecast records used to reconstruct the draft tables. |
| [evidence/](evidence/restart_20261009/) | Original aggregate results and verification records. |

The [formal historical protocol](configs/btc_weekly_holdout_protocol_v1.json) fixes the primary comparison to online Kalman versus fixed OLS on 90 scheduled weeks. The included preflight and scoring tools check protocol pins and accept a recorded ledger. The formal market-data run is pending. The historical calibration verifier and exact raw-response archive verifier require the original local development artifacts.


