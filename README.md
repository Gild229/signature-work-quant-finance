# Quant Finance: Kalman Filter and Time series based Price-Volume Model

Signature Work research progress snapshot as of 26 November 2026 (Asia/Shanghai). The project compares a versioned AI agent with a Kalman-based quantitative method using common information and execution rules. A matched fixed-coefficient control is retained for the Kalman comparison.

## Current status

| Research work | Verified development status |
| --- | --- |
| BTC spot preparation | 3,226 Binance BTCUSDT daily bars from January 2018 to October 2026. The pipeline includes quality checks, six candidate price-volume features, next-day open-to-close labels, chronological splits and training-only scaling. |
| Polymarket common inputs | 18 BTC threshold event groups, 198 conditions and 396 native tokens. All 18 groups are development data. |
| Early model outputs | Both methods produced outputs for 135 of 154 cases across 14 early event groups. The agent produced candidate Yes settlement probabilities. Kalman produced next-observed-trade-price proxies. These outputs remain unscored. |
| Historical execution evidence | 159 paired book times were checked for dated execution terms. Zero were admitted under the documented requirements. |
| Offline verification | Ten archived preparation checks reproduced, covering timestamp diagnostics, execution evidence, the LaTeX table, recorded transport and simulated cash accounting. |
| Reviewer verification | A fresh copy of this repository can reconcile the reported coverage and replay 54 artificial checks across agent reply validation, fixed and online Kalman, and paper execution. |
| Prospective protocol candidate | An offline preflight checks 13 artificial cases spanning common submissions, execution terms, quote age, fees and event-level cash reconciliation. The excluded two-source sample established transport. A permitted source for complete contemporaneous execution terms remains open. |
| Formal comparison | After-cost strategy net return is the selected direction. The exact metric, data route and protocol are pending. Formal scoring and prospective sessions have yet to start. |

## Repository contents

- [Code](code/) contains the BTC data-preparation pipeline and the Polymarket benchmark, audit, and offline replay scripts. The [Kalman kernel](src/user_kalman_kernel.py) is the pinned numerical kernel used by the development adapter.
- [Protocol review](configs/polymarket_net_return_protocol_review_v0_4.json) records the decisions required before evaluation. The [December plan](configs/december_submission_plan_v0_2.json) keeps the 31 December 2026 submission-readiness milestone and March 2027 manuscript target.
- [Evidence](evidence/restart_20261009/) contains selected original completion records. Start with the [common-input receipt](evidence/restart_20261009/polymarket_shared_development_inputs_20261126/completion.json), [execution coverage receipt](evidence/restart_20261009/polymarket_exact_roster_execution_evidence_20261126/completion.json) and [offline reproduction receipt](evidence/restart_20261009/polymarket_execution_preparation_offline_20261126/completion.json).
- [Overleaf materials](deliverables/Signature_Work_Overleaf_2026-11-06/) contain the writing scaffold, the AI-assisted development evidence appendix and the aggregate tables for student review.

## Review the evaluation design

The [protocol review](configs/polymarket_net_return_protocol_review_v0_4.json) compares two paths. A prospective paper evaluation needs agreed collection times and common execution rules before launch. Historical replay needs order-book depth and dated terms that support both methods at the same decision times. The exact return denominator, fees, exit and treatment of unavailable fills are open for review.

The [prospective candidate](configs/polymarket_prospective_net_return_candidate_v0_5.json) recommends collecting contemporaneous data first, conditional on access to the required fields through a permitted source. The archived historical check found zero admitted terms among 159 paired book times. The excluded public sample showed that the best levels could still be older than 56 seconds after subsequent feed messages. [Offline candidate receipt](evidence/restart_20261009/polymarket_prospective_net_return_candidate_20261126/completion.json)

Run the offline candidate rehearsal from the repository root.

```bash
python3 -I -B code/201_preflight_polymarket_prospective_net_return.py --rehearse
```

The proposed clock and capital settings remain subject to review. The rehearsal computes artificial account results and checks that missing or unresolved cases stay unavailable. It does not start data collection or evaluate a market strategy.

## Verify the development snapshot

From the repository root, run this command with Python 3.11 or later and NumPy installed.

```bash
python3 -I -B code/verify_reviewer_snapshot.py
```

The command checks 13 archived receipt hashes, reconciles the output and execution coverage counts, and replays 54 artificial checks offline. These checks exercise the code and reproduce development summaries. The archived receipts preserve their original paths. The full archived runs require the original data, environment and applicable source permissions. This snapshot includes selected evidence summaries and omits raw data, private correspondence, credentials, model weights and runtime caches. Dataset and model rights remain governed by their respective providers.
