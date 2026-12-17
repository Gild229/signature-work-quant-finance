"""Rebuild the Section 8 post hoc tables from two archived weekly extracts."""
import argparse
import csv
from datetime import date, timedelta
from hashlib import sha256
from math import isfinite, sqrt
from pathlib import Path
from statistics import fmean, median, pstdev

HERE = Path(__file__).resolve().parent


def load(directory, name, n, start, digest):
    raw = (directory / name).read_text(encoding="utf-8-sig")
    if sha256(raw.encode()).hexdigest() != digest:
        raise ValueError(f"Unexpected source data in {name}")
    rows = list(csv.DictReader(raw.splitlines()))
    dates = [date.fromisoformat(start) + timedelta(weeks=i) for i in range(n)]
    if [r.pop("week") for r in rows] != [d.isoformat() for d in dates]:
        raise ValueError(f"Calendar mismatch in {name}")
    data = [{k: float(v) for k, v in row.items()} for row in rows]
    if not all(isfinite(x) for row in data for x in row.values()):
        raise ValueError(f"Missing or invalid value in {name}")
    return [dict(r, week=d.isoformat()) for r, d in zip(data, dates)]


def score(rows, forecast, absolute=False):
    errors = [abs(r["realized"] - r.get(forecast, forecast)) for r in rows]
    return fmean(errors) if absolute else sqrt(fmean(e * e for e in errors))


def table(title, columns, rows):
    def line(cells):
        return "| " + " | ".join(f"{v:.2f}" if isinstance(v, float) else str(v)
                                  for v in cells) + " |"
    return "\n".join(["## " + title, "", line(columns),
                      line(["---"] + ["---:"] * (len(columns)-1)),
                      *[line(row) for row in rows]])


def adjustment_counts(rows, reference):
    counts = [0, 0, 0]
    for r in rows:
        d = r["kalman"] - r[reference]
        e = r["realized"] - r[reference]
        if d * e == 0 or abs(e - d) == abs(e):
            raise ValueError("Unclassified tie in the adjustment analysis")
        counts[2 if d * e < 0 else int(abs(e - d) > abs(e))] += 1
    return counts + [len(rows)]


def levels(rows):
    y = [r["realized"] for r in rows]
    return [len(rows), fmean(y), median(y)] + [
        score(rows, key) for key in (304, "smollm2", "training_mean", 0)]


def prompt_changes(group, rows):
    interventions = ("repeat", "query_flip", "reverse_seven", "last_label_flip")
    return [group, len(rows)] + [
        sum(r["c_base"] != r[key] for r in rows) for key in interventions]


def deviations(rows):
    delta = [abs(r["deepseek"] - r["realized"]) - abs(56 - r["realized"])
             for r in rows if r["deepseek"] != 56]
    return [len(delta), sum(d < 0 for d in delta), sum(d > 0 for d in delta),
            score(rows, "deepseek"), score(rows, 56),
            score(rows, "deepseek", True), score(rows, 56, True)]


def reversals(rows):
    a, b = score(rows, "deepseek"), score(rows, 56)
    yield ["Full sample", a, b]
    for i, row in enumerate(rows):
        subset = rows[:i] + rows[i+1:]
        x, y = score(subset, "deepseek"), score(subset, 56)
        if (x - y) * (a - b) < 0:
            yield [row["week"], x, y]


def datasets(directory=HERE):
    dev = load(directory, "development.csv", 104, "2023-01-02",
               "a4916fe97fa943d8fad1fa99c9c39a98d7e6a6bf649a068149234c35969bb839")
    hist = load(directory, "historical.csv", 90, "2025-01-06",
                "883a102000b90111f3576bcb6278adc10c9eb70c1e80a875335b8987fda833ad")
    return dev, hist


def rebuild():
    dev, hist = datasets()
    periods = ["Measure", "Development", "Historical"]
    yield "# Section 8. Post hoc diagnostics\n\nAll returns, RMSEs and MAEs are in basis points."
    yield table("10. Weekly Kalman forecasts relative to each benchmark",
                ["Outcome", "Fixed OLS", "Expanding OLS"],
                zip(["Correct direction, smaller error", "Overshoot, larger error",
                     "Opposite direction", "Weeks"],
                    adjustment_counts(hist, "fixed_ols"), adjustment_counts(hist, "expanding_ols")))
    sd = [pstdev(r[k] for r in hist) for k in ("fixed_ols", "expanding_ols", "kalman")]
    yield ("Population SD of historical forecasts in bp. Fixed OLS %.2f, "
           "expanding OLS %.2f, Kalman %.2f." % tuple(sd))
    yield table("11. Realized returns and forecast accuracy", periods,
                zip(["Weeks", "Mean realized return", "Median realized return",
                     "RMSE of +304", "SmolLM2 RMSE", "Training mean RMSE", "Zero RMSE"],
                    levels(dev), levels(hist)))
    yield table("12. Weeks with changed predictions relative to C-BASE",
                ["C-BASE value", "Weeks", "Repeat", "Query sign", "First seven reversed", "Final label sign"],
                [prompt_changes("+56", [r for r in dev if r["c_base"] == 56]),
                 prompt_changes("Other", [r for r in dev if r["c_base"] != 56]),
                 prompt_changes("All", dev)])
    yield table("13. Original DeepSeek forecasts relative to +56", periods,
                zip(["Departures from +56", "Smaller error", "Larger error",
                     "DeepSeek RMSE", "RMSE of +56", "DeepSeek MAE", "MAE of +56"],
                    deviations(dev), deviations(hist)))
    yield table("14. Historical omissions that reversed the RMSE ranking",
                ["Week omitted (UTC)", "DeepSeek RMSE", "RMSE of +56"], reversals(hist))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Compare with tables.md")
    text = "\n\n".join(rebuild()) + "\n"
    if parser.parse_args().check:
        if text != (HERE / "tables.md").read_text(encoding="utf-8"):
            raise SystemExit("Rebuilt results differ from tables.md")
        print("All five tables match.")
    else:
        print(text, end="")
