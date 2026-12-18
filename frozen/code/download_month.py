"""Monthly Binance Vision BTCUSDT spot archive ingestion helpers."""

import calendar
import csv
import io
import math
import ssl
from datetime import datetime, timedelta, timezone
from urllib.request import Request, urlopen

import certifi


SYMBOL = "BTCUSDT"
TERMS = "https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md"


def fetch(url):
    context = ssl.create_default_context(cafile=certifi.where())
    request = Request(url, headers={"User-Agent": "SignatureWork-academic-data/1.0"})
    with urlopen(request, context=context, timeout=30) as response:
        return response.read()


def save_unchanged(path, content):
    """Keep existing source files; stop if a provider has revised an archive."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != content:
            raise ValueError(f"Existing file differs; inspect before replacing: {path}")
    else:
        path.write_bytes(content)


def parse_bars(csv_text, month):
    start = datetime.strptime(month, "%Y-%m").replace(tzinfo=timezone.utc)
    expected_days = calendar.monthrange(start.year, start.month)[1]
    # Binance changed spot archive timestamps from milliseconds to microseconds in 2025.
    unit = "us" if start.year >= 2025 else "ms"
    ticks_per_day = 86_400 * (1_000_000 if unit == "us" else 1_000)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    output = []

    for index, row in enumerate(csv.reader(io.StringIO(csv_text))):
        if len(row) != 12:
            raise ValueError(f"Row {index + 1}: expected 12 source fields")
        opening_tick, closing_tick = int(row[0]), int(row[6])
        open_time = epoch + timedelta(microseconds=opening_tick * (1 if unit == "us" else 1_000))
        if open_time != start + timedelta(days=index):
            raise ValueError(f"Row {index + 1}: unexpected date, gap, duplicate or ordering")
        if closing_tick != opening_tick + ticks_per_day - 1:
            raise ValueError(f"Row {index + 1}: unexpected bar closing timestamp")

        prices = [float(row[i]) for i in (1, 2, 3, 4)]
        volume, quote_volume = float(row[5]), float(row[7])
        if not all(math.isfinite(v) for v in prices + [volume, quote_volume]):
            raise ValueError(f"Row {index + 1}: non-finite value")
        opening, high, low, close = prices
        if min(prices) <= 0 or not (low <= min(opening, close) <= max(opening, close) <= high):
            raise ValueError(f"Row {index + 1}: invalid OHLC prices")
        if volume < 0 or quote_volume < 0 or int(row[8]) < 0:
            raise ValueError(f"Row {index + 1}: negative volume or trade count")

        output.append({
            "date": open_time.date().isoformat(), "symbol": SYMBOL,
            "exchange": "Binance", "open_time_utc": open_time.isoformat(),
            "bar_end_exclusive_utc": (open_time + timedelta(days=1)).isoformat(),
            "open": row[1], "high": row[2], "low": row[3], "close": row[4],
            "volume_btc": row[5], "quote_volume_usdt": row[7], "trade_count": row[8],
        })

    if len(output) != expected_days:
        raise ValueError(f"Expected {expected_days} daily bars; received {len(output)}")
    return output, unit
