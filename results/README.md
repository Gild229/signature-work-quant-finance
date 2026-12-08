# Archived development forecasts

The numeric archive records the five original LLM configurations, the reversed DeepSeek example order and the three DeepSeek prompt variants. Each row gives a method, target week, forecast status and, where valid, an integer forecast in basis points. The archive covers the 104 published development weeks for each of its nine configurations.

The rows come from the preserved development runs. They omit raw prompts, raw model replies, market bars, features and realized returns. The replay regenerates outcomes from the separately downloaded Binance Vision source and reconstructs the statistical baselines from the frozen initial calibration. `paper_results.json` is written to the selected run directory.

The [original archive verification](../evidence/restart_20261009/btc_weekly_first_draft_reproduction_20261208/verification.json) audited 936 archived response records across the main benchmark and diagnostics. The [development receipt](../evidence/restart_20261009/btc_weekly_development_20261208/completion.json) documents the source files, configurations and aggregate results. The archive is evidence from completed historical development runs.

## Submission verification

The submission check re-downloaded all 84 source months and rebuilt 2,557 daily bars and 362 weekly rows. The weekly CSV matched the original SHA-256. The archived replay from a clean checkout reproduced all 11 main table rows on 104 scheduled weeks and the DeepSeek ablation table on its 11 common weeks.

Fresh local inference generated 936 records and matched the archived status and accepted prediction on 931. The discrepancies were three records in original-order DeepSeek, one in the unchanged-prompt empty-list variant and one in the mandatory-integer variant. All four other checkpoints and the reversed-order and cleaned-prompt variants matched. All three ablations reproduced their original counts of valid, invalid and abstained responses. These runs used the development dates. The archived tables remain the numerical reference for the draft.

Market-data attribution belongs to Binance Vision. The forecast records and aggregate research outputs based on those data are provided for noncommercial academic use under the [Binance Vision dataset terms](https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md) and [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/). The conversion uses UTC daily spot bars, three weekly price--volume features and integer-basis-point forecast outputs. See the [data guide](../data/README.md) for the source and schema.
