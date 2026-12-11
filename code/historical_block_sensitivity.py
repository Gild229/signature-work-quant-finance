"""Compare 2-, 4-, and 8-week bootstrap intervals for the historical BTC ledger."""

import csv
from hashlib import sha256
from importlib import import_module
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "frozen" / "code"))
scorer = import_module("224_score_btc_weekly_holdout")


def main():
    """Score the archived paired losses using the frozen calendar, seed, and draw count."""
    protocol_bytes = (ROOT / "frozen/configs/btc_weekly_holdout_protocol_v1.json").read_bytes()
    ledger = scorer.parse((ROOT / "paper/ledger.json").read_bytes())
    if ledger["protocol_sha256"] != sha256(protocol_bytes).hexdigest():
        raise ValueError("Ledger and scoring protocol checksums do not match")
    protocol = scorer.parse(protocol_bytes)
    weeks, outcomes, forecasts, _ = scorer.collect(protocol, ledger["rows"])
    candidate = protocol["primary_comparison"]["candidate"]
    references = (
        protocol["primary_comparison"]["reference"],
        protocol["secondary_comparison"]["updating_control"],
    )
    scheduled = set(weeks)
    if any(forecasts[method].keys() != scheduled for method in (candidate, *references)):
        raise ValueError("Each comparison requires forecasts and outcomes for the entire historical calendar")

    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow([
        "candidate", "reference", "n", "block_weeks",
        "mean_difference_bp2", "lower_95_bp2", "upper_95_bp2",
    ])
    for reference in references:
        for block in (2, 4, 8):
            settings = {**protocol["paired_interval"], "block_weeks": block}
            metrics = scorer.paired_metrics(outcomes, forecasts[candidate], forecasts[reference], settings)
            writer.writerow([
                candidate, reference, metrics["n"], block, metrics["mean_paired_mse_difference_bp_squared"],
                *metrics["paired_block_95_interval_bp_squared"],
            ])


if __name__ == "__main__":
    main()
