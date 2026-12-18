"""Reconstruct the six historical paired intervals without importing the frozen scorer."""
import argparse
from datetime import date, timedelta
from hashlib import sha256
import json
import math
from pathlib import Path
from runpy import run_path

ROOT = Path(__file__).resolve().parents[1]
LAYOUT = run_path(str(ROOT / "frozen/paths.py"))
ARCHIVE_PATHS = {"ledger.json": "paper/ledger.json", "score.json": "paper/formal_score.json"}
ARCHIVE_PATHS.update({f"frozen/{original}": f"frozen/{short}"
                      for short, original in LAYOUT["ARCHIVE_PATHS"].items()})
WEEKS = 90
BLOCKS = (2, 4, 8)
DRAWS = 4000
SEED = 20261208
REFERENCES = ("fixed_ols", "expanding_ols")
PROTOCOL = "frozen/configs/btc_weekly_holdout_protocol_v1.json"
PINS = {
    "ledger.json": "d9144c310ed164b9680b20dbe4cd1e258c15d3dcbbe8fe26ac44918335b16dcf",
    "score.json": "5069a0b5c29aec9b2ff8fc9cf5b414af55d1f538df1aa96c0e3de6da0632af30",
    PROTOCOL: "d557c12e052ddf99f28a5e8f1e504a709ecf691cb2dbbc71b509c87e7d2ff70b",
}


def paired_losses(rows):
    """Return one loss series per OLS comparator on the exact scheduled calendar."""
    dates = [(date(2025, 1, 6) + timedelta(weeks=i)).isoformat() for i in range(WEEKS)]
    if [row["target_week_start_utc"] for row in rows] != dates:
        raise ValueError("Expected 90 consecutive paired weeks starting 2025-01-06")

    def valid(value):
        return type(value) in (float, int) and math.isfinite(value) and value >= -1

    differences = {key: [] for key in REFERENCES}
    for day, row in zip(dates, rows, strict=True):
        outcome = row["realized_return"]
        if not valid(outcome):
            raise ValueError(f"{day}: invalid historical outcome")
        loss = {}
        for key in ("online_kalman", *REFERENCES):
            record = row["forecasts"][key]
            if record["status"] != "ok" or not valid(record["prediction_decimal"]):
                raise ValueError(f"{day}: missing valid paired forecast for {key}")
            error = 10000 * (record["prediction_decimal"] - outcome)
            loss[key] = error * error
        for key in REFERENCES:
            differences[key].append(loss["online_kalman"] - loss[key])
    return dates, differences


def archive_bytes(bundle, name):
    """Read the bytes pinned by the evidence archive from a repository checkout."""
    path = bundle / ARCHIVE_PATHS.get(name, name)
    if not path.resolve().is_relative_to(bundle.resolve()):
        raise ValueError(f"Invalid archive path: {name}")
    raw = path.read_bytes()
    # Match frozen/run_benchmark.py without writing to the locked source files.
    if name.startswith("frozen/code/") and name.endswith(".py"):
        return LAYOUT["archived_source"](raw)
    return raw


def recompute(bundle):
    import numpy as np

    inputs = {}
    for name, expected in PINS.items():
        raw = archive_bytes(bundle, name)
        if sha256(raw).hexdigest() != expected:
            raise ValueError(f"Historical sensitivity archive mismatch: {name}")
        inputs[name] = json.loads(raw)
    ledger, score = inputs["ledger.json"], inputs["score.json"]
    settings = inputs[PROTOCOL]["paired_interval"]
    if (settings["block_weeks"], settings["draws"], settings["seed"]) != (4, DRAWS, SEED):
        raise ValueError("Frozen bootstrap settings differ")
    if (ledger["protocol_sha256"] != PINS[PROTOCOL] or score["protocol_sha256"] != PINS[PROTOCOL]
            or score["ledger_sha256"] != PINS["ledger.json"]):
        raise ValueError("Historical ledger, score and protocol do not match")
    dates, losses = paired_losses(ledger["rows"])
    comparisons = {}
    for key, field in zip(REFERENCES, ("primary_comparison", "online_kalman_vs_expanding_ols"), strict=True):
        values = np.asarray(losses[key], dtype=np.float64)
        intervals = {}
        for block in BLOCKS:
            rng = np.random.Generator(np.random.PCG64(SEED))
            starts = rng.integers(WEEKS, size=(DRAWS, math.ceil(WEEKS / block)))
            # Trim the final block only after wrapping indices around the 90-week calendar.
            indices = starts.repeat(block, axis=1)[:, :WEEKS] + np.arange(WEEKS) % block
            means = values[indices % WEEKS].mean(axis=1)
            intervals[str(block)] = np.quantile(means, [0.025, 0.975], method="linear").tolist()
        mean = float(values.mean())
        saved = score[field]
        if (saved["sample_dates"] != dates or saved["n"] != WEEKS
                or saved["mean_paired_mse_difference_bp_squared"] != mean
                or saved["paired_block_95_interval_bp_squared"] != intervals["4"]):
            raise ValueError(f"{key}: recomputation disagrees with frozen four-week score")
        comparisons[key] = {"mean_difference_bp_squared": mean,
                            "nominal_95_percent_interval_bp_squared": intervals}
    return {
        "candidate": "online_kalman", "n_paired_weeks": WEEKS,
        "first_week_utc": dates[0], "last_week_utc": dates[-1],
        "draws": DRAWS, "seed": SEED, "prespecified_block_weeks": 4,
        "post_hoc_block_weeks": [2, 8], "comparisons": comparisons,
    }


def check_record(bundle, result, path):
    record = json.loads(path.read_bytes())
    for name, digest in record["archive_files_sha256"].items():
        if sha256(archive_bytes(bundle, name)).hexdigest() != digest:
            raise ValueError(f"Historical sensitivity archive mismatch: {name}")
    if not PINS.items() <= record["archive_files_sha256"].items():
        raise ValueError("Missing frozen input digests in historical record")
    for field, value in result.items():
        if value != record[field]:
            raise ValueError(f"{path.name}: {field} disagrees with independent 90-week recomputation")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle-dir", type=Path, default=ROOT, help="Repository root containing paper/ and frozen/.")
    parser.add_argument("--results", type=Path, help="Cross-check an archived record after recomputing.")
    args = parser.parse_args()
    result = recompute(args.bundle_dir)
    if args.results:
        check_record(args.bundle_dir, result, args.results)
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
