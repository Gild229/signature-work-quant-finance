# Quant Finance: Kalman Filter and Time series based Price-Volume Model

Signature Work research progress snapshot as of 7 December 2026 (Asia/Shanghai). The primary research task is to predict the next UTC day's open-to-close BTCUSDT spot return using Bitcoin price and volume bars. After-cost returns belong to a subsequent trading evaluation with shared execution rules. [Validation configuration](configs/btc_matched_validation_v1.json)

## Current status

| Research work | Verified development status |
| --- | --- |
| BTC spot preparation | 3,226 Binance BTCUSDT daily bars from January 2018 to October 2026. The pipeline includes quality checks, six candidate price-volume features, next-day open-to-close labels, chronological splits and training-only scaling. |
| BTC matched validation | All five forecasts cover the same 730 target bars. The training mean had the lowest error, with fixed OLS close behind. [Results and verification](evidence/restart_20261009/btc_matched_validation_20261207/completion.json) |
| BTC Agent momentum prototype | A five-day close-to-close rule replayed 23 November spot development dates. Five dates lacked the full window, and all 18 valid dates had negative momentum and a flat target. The assumed flat starting state produced zero entry and exit signals. [Replay receipt](evidence/restart_20261009/btc_agent_momentum_replay_20261203/completion.json) |
| BTC Agent moving-average composite factor | The student-selected 5/20/60/120-day composite produced factor values for all 23 November development dates after warm-up. Eight values were positive, one was zero and 14 were negative. [Receipt](evidence/restart_20261009/btc_agent_ma_composite_development_20261203/completion.json) |
| BTC archive reproduction | A portable verifier rebuilt the two BTCUSDT inputs from 106 monthly and 23 daily archive pairs and matched all six archived signal output hashes in a clean checkout. Direct public download and local cache modes both passed. [Verification record](evidence/restart_20261009/btc_ma_portable_archive_reproduction_20261207/completion.json) |
| Polymarket common inputs | 18 BTC threshold event groups, 198 conditions and 396 native tokens. These groups support a separate contract-level development benchmark using an adapted Kalman routine. |
| Early model outputs | Both methods produced outputs for 135 of 154 cases across 14 early event groups. The agent produced candidate Yes settlement probabilities. Kalman produced next-observed-trade-price proxies. These outputs remain unscored. |
| Historical Polymarket execution evidence | 159 paired book times were checked for dated execution terms. Zero were admitted under the documented requirements. |
| Offline verification | Ten archived preparation checks reproduced, covering timestamp diagnostics, execution evidence, the LaTeX table, recorded transport and simulated cash accounting. |
| Reviewer verification | A fresh copy of this repository can reconcile the reported coverage and replay 54 artificial checks across agent reply validation, fixed and online Kalman, and paper execution. |
| Polymarket protocol development | The v0.6 preflight tested a one-hour hold after modeled entry. It passed 13 artificial execution checks and four timing checks. |
| One-hour method rehearsal | On one previously inspected event, local SmolLM3 returned one numerical forecast and online Kalman returned four on the same input. Both used the shared action schema. No executable buy or net return was recorded. |
| Hosted model integration | The two pinned OpenRouter free endpoints advertised zero pricing and structured outputs. The same four Kalman forecasts reproduced. Authenticated inference awaits an API key. |
| Formal comparison | After-cost strategy net return is the selected direction. The full Agent strategy, authentic BTC model specification, traded instrument, holding period, data route and execution protocol remain pending. Formal scoring and prospective sessions have yet to start. |

## Repository contents

- [Code](code/) contains the BTC data-preparation pipeline and the Polymarket benchmark, audit, and offline replay scripts. The [Kalman kernel](src/user_kalman_kernel.py) is the pinned numerical kernel used by the development adapter.
- [Protocol review](configs/polymarket_net_return_protocol_review_v0_4.json) records the decisions required before evaluation. The [December plan](configs/december_submission_plan_v0_2.json) keeps the 31 December 2026 submission-readiness milestone and March 2027 manuscript target.
- [Evidence](evidence/restart_20261009/) contains selected original completion records. Start with the [common-input receipt](evidence/restart_20261009/polymarket_shared_development_inputs_20261126/completion.json), [execution coverage receipt](evidence/restart_20261009/polymarket_exact_roster_execution_evidence_20261126/completion.json) and [offline reproduction receipt](evidence/restart_20261009/polymarket_execution_preparation_offline_20261126/completion.json).
- [Overleaf materials](deliverables/Signature_Work_Overleaf_2026-11-06/) contain the writing scaffold, the AI-assisted development evidence appendix and the aggregate tables for student review.

## BTC Agent momentum prototype

The [strategy configuration](configs/btc_agent_momentum_v0_1.json) defines a five-day close-to-close momentum signal with a zero threshold. The [offline runner](code/205_run_btc_agent_momentum.py) reads a local UTC daily-bar CSV and emits an action and target position for the specified bar date and assumed current position. The prototype used the last available date in the archived November 1–23 spot development sample. Bar completion is recorded separately from historical data arrival. The run placed no orders, simulated no fills and computed no returns. It used an AI-assisted strategy specification and made no external model call.

The [sequential runner](code/206_replay_btc_agent_momentum.py) reuses the same one-day decision function. It writes a daily signal CSV and separate entry and exit CSVs. The last valid target is carried forward as the next decision's signal state, and an unavailable target leaves that state in place. The November 1–23 replay started flat and used only the existing November archive. Both entry and exit lists were empty. [Verification receipt](evidence/restart_20261009/btc_agent_momentum_replay_20261203/completion.json)

## BTC Agent moving-average composite factor

The [factor specification](configs/btc_agent_ma_composite_v0_1.json) and [offline runner](code/207_build_btc_agent_ma_composite.py) use the user-supplied scoring table to combine moving-average arrangement, spacing, and day-over-day direction. Tied adjacent averages contribute zero, and equally frequent opposing comparisons give a neutral arrangement score. The 120-day average and its prior-day value require 121 consecutive valid UTC closes. The development policy mapped the composite to a long-or-flat signal. The formal trading protocol remains open.

The [development policy](configs/btc_agent_ma_composite_policy_v0_1.json) uses a long target only when the composite, arrangement, and spacing are all strictly positive. The [replay runner](code/208_replay_btc_agent_ma_composite.py) produced 23 flat targets and zero entry or exit signals from the existing November 1–23 BTCUSDT spot archive. All 23 arrangement scores were negative, including the eight days with positive composite values. The run logged signals and simulated no fills or costs. [Verified replay receipt](evidence/restart_20261009/btc_agent_ma_composite_policy_replay_20261203/completion.json)

The unchanged MA policy was then replayed on all locally archived BTCUSDT UTC bars from 1 January 2018 through 23 November 2026. After 120 warm-up days, 3,129 days produced targets. There were 115 entries and 115 exits, with a median of 4 elapsed UTC days per closed signal position. The [holding-period script](code/209_summarize_btc_agent_ma_holding_periods.py) pairs the signal transitions. [Full-archive replay receipt](evidence/restart_20261009/btc_agent_ma_full_archive_replay_20261203/completion.json)

### Reproduce the BTC signal replay from a fresh checkout

From the repository root, use Python 3.11 or later with `certifi` installed. Verification used Python 3.13.1 and certifi 2026.10.23.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install certifi
sw_output=$(mktemp -d)
.venv/bin/python -I -B code/reproduce_btc_ma_development.py \
  --download --output-dir "$sw_output/replay"
```

The [source manifest](configs/btc_ma_development_archives.json) pins the exact Binance Vision BTCUSDT spot daily archive inputs and their published checksums. The repository carries the manifest and code. The verifier fetches the public assets over HTTPS and stops if a source is unavailable or revised. Those with the original files can replace `--download` with `--monthly-cache /path/to/monthly --daily-cache /path/to/daily`. Each cache directory holds the corresponding original ZIP files and their `.CHECKSUM` companions.

The verifier rebuilds and checks the two input CSVs, then compares all six replay output hashes with the archived receipt. The result folder contains `verification.json` and the six files under `signals/`. The run records target positions, signal changes and elapsed days. Data attribution and use are subject to the [Binance Vision dataset terms](https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md).

## Matched BTC return prediction on the validation period

The [validation configuration](configs/btc_matched_validation_v1.json) compares a fixed OLS model, an online robust Kalman model initialized from that same OLS fit, and a local date-blind few-shot SmolLM3 forecaster. Zero return and the historical training mean are reference forecasts. The 1,820 training rows and 730 validation rows use the same six predictors with training-only scaling. All arms consume predictors rounded to eight decimal places. The horizon is the next UTC open to close and every forecast is scored as a decimal return. Kalman assimilates only earlier validation labels whose bar end strictly precedes the current theoretical forecast origin. SmolLM3 uses 12 fixed, evenly spaced training demonstrations, no validation responses, and its pretrained weights. Its declared integer basis-point output is converted to decimal return. The fixed and online methods use different updating schedules by construction.

The comparison reports validation coverage, MSE, RMSE, MAE and matched-date loss differences with calendar-aware Bartlett HAC intervals. The [NeurIPS checklist](https://neurips.cc/public/guides/PaperChecklist) informs the reporting of settings, uncertainty and compute. [SmolLM3 was released in 2025](https://huggingface.co/blog/smollm3), after the 2023–24 validation period. The LLM results describe this retrospective replay. Prior training overlap cannot be ruled out, and independent forward evidence remains open. The LLM arm provides per-row numeric forecasts without an external tool loop.

| Forecast | RMSE (bp) | MAE (bp) | MSE skill vs. training mean |
| --- | ---: | ---: | ---: |
| Zero return | 256.60 | 177.96 | −0.54% |
| Training mean | 255.91 | 177.93 | 0.00% |
| Fixed OLS | 255.94 | 178.23 | −0.03% |
| Online Kalman | 294.94 | 214.87 | −32.84% |
| SmolLM3 | 277.88 | 192.18 | −17.91% |

The 7-day HAC 95% interval for SmolLM3 minus Kalman in mean squared loss was [−19,976, 430] bp². This interval includes zero. Kalman and SmolLM3 each had higher mean squared loss than fixed OLS. SmolLM3 generated seven distinct values and repeated −45 bp on 592 of 730 dates. The [run receipt](evidence/restart_20261009/btc_matched_validation_20261207/completion.json) records the full numerical results, intervals for 3, 7 and 14 days, and independent checks of the raw responses and statistical rerun. The final test and trading evaluation are pending.

### Rerun against the prepared inputs

Use the same layout as the numbered BTC preparation scripts. In a disposable checkout, copy the three BTC validation configs from `configs/` to `code/configs/`. Supply the prepared `code/data/` and `code/reports/` trees from the documented 03–08 BTC preparation pipeline. The prepared files are verified against their receipts. The benchmark does not open the held-aside test CSV. The validation run used Python 3.13.1, NumPy 2.5.4, pandas 3.1.1 and an Apple M2 with 8 GiB memory.

```bash
sw_output=$(mktemp -d)
python3 -I -B code/211_btc_validation_benchmark.py prepare --run-dir "$sw_output/validation" --kernel src/user_kalman_kernel.py
python3 -I -B code/211_btc_validation_benchmark.py statistical --run-dir "$sw_output/validation" --kernel src/user_kalman_kernel.py
SW_BTC_AGENT_ASSET_DIR=/path/to/pinned-assets python3 -I -B code/211_btc_validation_benchmark.py agent --run-dir "$sw_output/validation"
python3 -I -B code/211_btc_validation_benchmark.py score --run-dir "$sw_output/validation"
```

The local LLM runner expects the pinned [SmolLM3 GGUF revision](https://huggingface.co/ggml-org/SmolLM3-3B-GGUF/tree/4965cb60b150737b68a0408c36aeefb65078f894) and the [llama.cpp b12721](https://github.com/ggml-org/llama.cpp/releases/tag/b12721) macOS arm64 archive. It verifies the original weights, archive, executable and chat-template digests before running isolated prompts over local Metal. Per-row packets and raw responses remain in the run directory. The repository contains the experiment settings and aggregate verification evidence.

## Polymarket execution development

The [Polymarket protocol review](configs/polymarket_net_return_protocol_review_v0_4.json) considered two paths for that development market. A prospective paper evaluation needs agreed collection times and common execution rules before launch. Historical replay needs order-book depth and dated terms that support both methods at the same decision times. The exact return denominator, fees, exit and treatment of unavailable fills are open for review.

The [Polymarket candidate v0.6](configs/polymarket_prospective_net_return_candidate_v0_6.json) uses a one-hour interval for development. The formal holding period remains to be specified. The proposed decision and entry move 45 minutes earlier, giving a decision 105 minutes before the authenticated operational close and preserving a 34-minute, 30-second buffer between exit and close. Collection depends on permitted access to the needed fields. The archived historical check found zero admitted terms among 159 paired book times. [One-hour preflight receipt](evidence/restart_20261009/polymarket_prospective_one_hour_candidate_20261128/completion.json)

Run the offline candidate rehearsal from the repository root.

```bash
python3 -I -B code/202_preflight_polymarket_one_hour_net_return.py --rehearse
```

The proposed clock and capital settings remain subject to review. The rehearsal computes artificial account results and checks that missing or unresolved cases stay unavailable. It does not start data collection or evaluate a market strategy.

## One-hour forecast and action rehearsal

The candidate shared forecast is the change in the native Yes midpoint from modeled entry to modeled exit, 3,600 seconds later. It is expressed in absolute price basis points. A change from 0.42 to 0.44 is +200 bp. The existing April 29 BTC event archive provides transaction prices for a development proxy. Its replay clock uses the archive cutoff as the anchor, with a modeled 08:25:30 UTC entry and 09:25:30 UTC exit. The runner checks that changing trade and BTC close values at or after the decision leaves both methods' shared input unchanged.

The local agent and online Kalman receive the same price-volume features and earlier one-hour labels. The runner maps each forecast through the same rule into `polymarket_condition_action_intent_v1`, with `condition_id`, `status`, `asset_id`, `requested_shares`, `limit_price` and `reason_code`. A development threshold of 100 bp selects a directional signal. An eligible buy requires the mapped native Yes or No token and a verified ask. The archived event lacks verified asks for this rehearsal, so it yields no executable buys or after-cost returns. A fixed zero-change reference is included for debugging.

Run the [rehearsal script](code/203_rehearse_polymarket_one_hour_methods.py) with `--run-agent` to exercise the pinned local SmolLM3 runtime. Full reproduction requires the original project workspace, preserved source data and local runtime assets. The [completion record](evidence/restart_20261009/polymarket_one_hour_method_development_20261128/completion.json) summarizes the run and the independent repeat of the Kalman output.

The [OpenRouter runner](code/204_rehearse_polymarket_openrouter_one_hour.py) prepares separate parallel requests to pinned ERNIE and Particle free models using the same input as Kalman. Each hosted reply must supply a numerical prediction or a reason for abstaining in every eligible slot. Pass `--run` from a terminal with the original workspace available to enter the API key at a hidden prompt or use the `OPENROUTER_API_KEY` environment variable. The [preflight record](evidence/restart_20261009/polymarket_openrouter_one_hour_preflight_20261128/completion.json) contains catalog checks and the local Kalman rerun. Hosted inference has yet to run.

## Verify the development snapshot

From the repository root, run this command with Python 3.11 or later and NumPy installed.

```bash
python3 -I -B code/verify_reviewer_snapshot.py
```

The command checks 13 archived receipt hashes, reconciles the output and execution coverage counts, and replays 54 artificial checks offline. These checks exercise the code and reproduce development summaries. The archived receipts preserve their original paths. The full archived runs require the original data, environment and applicable source permissions. This snapshot includes selected evidence summaries and omits raw data, private correspondence, credentials, model weights and runtime caches. Dataset and model rights remain governed by their respective providers.
