# Historical market inputs

The source is the Binance Vision BTCUSDT spot archive at `https://data.binance.vision/data/spot/monthly/klines/BTCUSDT/1d/`. See the [Binance Vision dataset terms](https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md) and [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/).

The 90-week evaluation uses 21 monthly archives from January 2025 through September 2026 and the December 2024 archive for boundary features. The companion evidence archive retains the 22 provider ZIPs, their checksum files, and the original calibration inputs. The 14 completed days used for each feature packet precede the Sunday 23:55 UTC cutoff. The week starting December 30, 2024 crosses the reserved boundary, so its outcome is excluded from model updates and scoring.

Set `BUNDLE` to the extracted companion archive root. Rebuild the inputs from a GitHub checkout:

```sh
python code/prepare_inputs.py \
  --protocol frozen/configs/btc_weekly_holdout_protocol_v1.json \
  --archive-dir "$BUNDLE/data/binance_vision" \
  --calibration-dir "$BUNDLE/data/calibration" \
  --checkpoint "$BUNDLE/data/calibration/checkpoint.json" \
  --output-dir runs/rebuilt_data
```

The output includes the forecast-only feature packets, normalized daily bars, date index, data quality screen and source manifest. The preparer checks the compressed source bytes against the provider checksums and handles the transition from milliseconds in December 2024 to microseconds in January 2025. The archive's bar timestamps describe candle intervals. Actual live availability would require independently recorded receipt times.

The [development data guide](../frozen/data/README.md) covers the separate January 2018 to December 2024 development source.
