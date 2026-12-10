# Rebuild the final draft’s historical scores, tables, and figures.
import argparse
from pathlib import Path
from shutil import copyfile
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description="Rebuild the final draft's historical scores and exhibits")
    parser.add_argument("--output", type=Path, default=Path("runs/rebuild"))
    args = parser.parse_args()

    root = Path(__file__).resolve().parent
    output = args.output.resolve()
    try:
        output.mkdir(parents=True)
        (output / "development").mkdir()
        for source, destination in (
            ("paper/ledger.json", "ledger.json"),
            ("paper/execution_attempts.jsonl", "execution.jsonl"),
            ("paper/development_scores.json", "development/paper_results.json"),
            ("frozen/results/archived_predictions.csv", "development/archived_predictions.csv"),
        ):
            copyfile(root / source, output / destination)

        subprocess.run([
            sys.executable, "-I", "-B", str(root / "frozen/code/224_score_btc_weekly_holdout.py"),
            "--protocol", str(root / "frozen/configs/btc_weekly_holdout_protocol_v1.json"),
            "--ledger", str(output / "ledger.json"), "--output", str(output / "score.json"),
        ], check=True)
        subprocess.run([
            sys.executable, "-B", str(root / "code/build_exhibits.py"), "--run-dir", str(output),
        ], check=True)
    except FileExistsError:
        parser.exit(1, f"Output already exists: {output}. Choose a new output directory.\n")
    except (OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Reproduction failed: {error}\n")
    print(f"Historical scores: {output / 'score.json'}")
    print(f"Tables and figures: {output / 'exhibits'}")


if __name__ == "__main__":
    main()
