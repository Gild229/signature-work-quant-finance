"""AI-assisted data-ingestion example for student review.

Downloads real Binance spot bars. It does not train a model or backtest a strategy.
Data attribution: Binance Vision; dataset terms apply (CC BY-NC-SA 4.0).
"""

import calendar
import csv
import hashlib
import io
import json
import math
import ssl
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen

import certifi


SYMBOL = "BTCUSDT"
MONTH = "2026-10"  # Development sample, not an independent evaluation period.
ROOT = Path(__file__).resolve().parent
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


def main():
    name = f"{SYMBOL}-1d-{MONTH}"
    url = f"https://data.binance.vision/data/spot/monthly/klines/{SYMBOL}/1d/{name}.zip"
    checksum_bytes = fetch(url + ".CHECKSUM")
    checksum_parts = checksum_bytes.decode("utf-8").strip().split()
    if len(checksum_parts) != 2 or checksum_parts[1].lstrip("*") != name + ".zip":
        raise ValueError("Checksum file does not identify the requested archive")
    archive_bytes = fetch(url)
    actual_hash = hashlib.sha256(archive_bytes).hexdigest()
    if actual_hash.lower() != checksum_parts[0].lower():
        raise ValueError("Archive does not match the publisher's SHA-256")

    raw = ROOT / "data" / "raw" / "binance"
    save_unchanged(raw / (name + ".zip"), archive_bytes)
    save_unchanged(raw / (name + ".zip.CHECKSUM"), checksum_bytes)
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        if archive.namelist() != [name + ".csv"]:
            raise ValueError("Unexpected files in ZIP archive")
        source_csv = archive.read(name + ".csv")
    save_unchanged(raw / (name + ".csv"), source_csv)
    bars, timestamp_unit = parse_bars(source_csv.decode("utf-8-sig"), MONTH)

    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=list(bars[0]))
    writer.writeheader()
    writer.writerows(bars)
    output = ROOT / "data" / "processed" / (name + ".csv")
    save_unchanged(output, buffer.getvalue().encode("utf-8"))

    manifest = {
        "downloaded_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_url": url, "sha256": actual_hash, "rows": len(bars),
        "first_date": bars[0]["date"], "last_date": bars[-1]["date"],
        "source_timestamp_unit": timestamp_unit, "bar_timezone": "UTC",
        "zero_volume_rows": sum(float(b["volume_btc"]) == 0 for b in bars),
        "terms_url": TERMS, "attribution": "Binance Vision",
        "license": "CC BY-NC-SA 4.0 and Binance Vision dataset terms",
        "use": "data ingestion and development; no model or strategy result",
        "code_assistance": "AI-assisted; student review pending",
    }
    manifest_path = raw / (name + ".manifest.json")
    if manifest_path.exists():
        previous = json.loads(manifest_path.read_text(encoding="utf-8"))
        for key in ("source_url", "sha256", "rows", "first_date", "last_date", "source_timestamp_unit"):
            if previous.get(key) != manifest[key]:
                raise ValueError(f"Existing manifest disagrees with the data: {key}")
    else:
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Real market data: {len(bars)} daily bars, {bars[0]['date']} to {bars[-1]['date']} (UTC)")
    print(f"Source checksum, timestamps and basic OHLCV checks passed.\nSaved: {output}")
    print("Data ingestion only. No model training, backtest or strategy-return result.")


if __name__ == "__main__":
    main()
