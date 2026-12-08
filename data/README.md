# BTCUSDT development data

The weekly development benchmark uses Binance Vision BTCUSDT spot daily candles from January 2018 through December 2024. The 84 monthly archives contain 2,557 UTC daily bars. Retrieve the source files under the publisher's dataset terms and CC BY-NC-SA 4.0. Attribute the data to Binance Vision and identify the conversion to the processed CSV schema when sharing permitted adaptations. [Binance Vision dataset terms](https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md) · [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/)

With `certifi` available in the Python environment, run from the repository root.

```bash
python3 -I -B code/03_download_btc_history.py --work-dir /absolute/path/to/market
```

The downloader accepts narrower ranges within the development period via `--start-month` and `--end-month`. It verifies each ZIP against the publisher's SHA-256 before processing and reuses existing ZIP and `.CHECKSUM` pairs. The following paths are relative to `--work-dir`.

| Path | Contents |
|---|---|
| `data/raw/binance/BTCUSDT-1d-YYYY-MM.zip` and `.zip.CHECKSUM` | Publisher archive and checksum |
| `data/raw/binance/BTCUSDT-1d-YYYY-MM.csv` and `.manifest.json` | Extracted source CSV and source verification record |
| `data/processed/BTCUSDT-1d-YYYY-MM.csv` | One row per complete UTC calendar day, sorted in date order |
| `reports/quality/BTCUSDT-1d-2018-01_2024-12-download.json` | Archive and CSV hashes, day counts, and acquisition status |

The processed header is `date,symbol,exchange,open_time_utc,bar_end_exclusive_utc,open,high,low,close,volume_btc,quote_volume_usdt,trade_count`. `date` is the UTC bar's opening date. The bar runs from that day's midnight to the following midnight, with the end excluded. BTC and USDT are the units for base and quote volume respectively. Bar-end timestamps describe the candle interval.

The [weekly development receipt](../evidence/restart_20261009/btc_weekly_development_20261208/completion.json) pins all 84 processed file hashes and the exact derived `weekly.csv` hash `115d045bd83169878b0fcaa32700452c2cb9fc43584a26f9bd2db471ab5ea7be`. Use `MARKET/data/processed` as the input to the weekly dataset builder, where `MARKET` is the chosen `--work-dir`. The formal historical holdout begins on January 1, 2025 and uses a separate protocol.
