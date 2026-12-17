# Section 8. Post hoc diagnostics

All returns, RMSEs and MAEs are in basis points.

## 10. Weekly Kalman forecasts relative to each benchmark

| Outcome | Fixed OLS | Expanding OLS |
| --- | ---: | ---: |
| Correct direction, smaller error | 38 | 40 |
| Overshoot, larger error | 8 | 8 |
| Opposite direction | 44 | 42 |
| Weeks | 90 | 90 |

Population SD of historical forecasts in bp. Fixed OLS 53.86, expanding OLS 51.26, Kalman 243.03.

## 11. Realized returns and forecast accuracy

| Measure | Development | Historical |
| --- | ---: | ---: |
| Weeks | 104 | 90 |
| Mean realized return | 191.21 | -0.82 |
| Median realized return | 23.54 | -4.89 |
| RMSE of +304 | 711.72 | 647.23 |
| SmolLM2 RMSE | 711.72 | 647.54 |
| Training mean RMSE | 713.80 | 574.85 |
| Zero RMSE | 728.27 | 570.96 |

## 12. Weeks with changed predictions relative to C-BASE

| C-BASE value | Weeks | Repeat | Query sign | First seven reversed | Final label sign |
| --- | ---: | ---: | ---: | ---: | ---: |
| +56 | 95 | 0 | 6 | 0 | 95 |
| Other | 9 | 1 | 5 | 9 | 8 |
| All | 104 | 1 | 11 | 9 | 103 |

## 13. Original DeepSeek forecasts relative to +56

| Measure | Development | Historical |
| --- | ---: | ---: |
| Departures from +56 | 9 | 11 |
| Smaller error | 2 | 6 |
| Larger error | 7 | 5 |
| DeepSeek RMSE | 725.18 | 571.61 |
| RMSE of +56 | 715.61 | 573.78 |
| DeepSeek MAE | 519.55 | 433.69 |
| MAE of +56 | 510.30 | 432.93 |

## 14. Historical omissions that reversed the RMSE ranking

| Week omitted (UTC) | DeepSeek RMSE | RMSE of +56 |
| --- | ---: | ---: |
| Full sample | 571.61 | 573.78 |
| 2026-01-26 | 565.03 | 563.38 |
| 2026-02-02 | 569.44 | 568.72 |
