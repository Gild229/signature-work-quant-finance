from pathlib import Path


ARCHIVE_PATHS = {
    "code/build_dataset.py": "code/216_build_btc_weekly_dataset.py",
    "code/benchmark.py": "code/217_btc_weekly_development_benchmark.py",
    "code/audit.py": "code/219_audit_btc_weekly_benchmark.py",
    "code/deepseek_no_examples.py": "code/220_replay_btc_weekly_deepseek_no_examples.py",
    "code/deepseek_clean.py": "code/221_replay_btc_weekly_deepseek_clean_prompt.py",
    "code/deepseek_integer.py": "code/222_replay_btc_weekly_deepseek_required_integer.py",
    "code/preflight.py": "code/223_preflight_btc_weekly_holdout.py",
    "code/score_holdout.py": "code/224_score_btc_weekly_holdout.py",
    "code/check_calibration.py": "code/225_verify_btc_weekly_calibration.py",
    "code/split_sensitivity.py": "code/226_btc_weekly_split_sensitivity.py",
    "code/model_runner.py": "code/btc_validation_expanded_agent.py",
    "code/local_agent.py": "code/btc_validation_local_agent.py",
    "code/kalman.py": "code/btc_validation_kalman.py",
    "code/baselines.py": "code/btc_weekly_baselines.py",
    "code/llm.py": "code/btc_weekly_llm.py",
    "code/replay.py": "code/replay_paper_predictions.py",
    "configs/models.json": "configs/btc_expanded_validation_v1.json",
    "configs/development.json": "configs/btc_weekly_development_v1.json",
    "configs/holdout.json": "configs/btc_weekly_holdout_protocol_v1.json",
    "configs/splits.json": "configs/btc_weekly_split_sensitivity_v1.json",
    "configs/deepseek.jinja": "configs/deepseek_direct_compat.jinja",
    "code/scoring.py": "code/btc_weekly_scoring.py",
    "src/kernel.py": "src/user_kalman_kernel.py",
    "evidence/calibration.json": "evidence/restart_20261009/btc_weekly_calibration_lock_20261208/completion.json",
    "evidence/deepseek_clean.json": "evidence/restart_20261009/btc_weekly_deepseek_clean_prompt_20261208/completion.json",
    "evidence/deepseek_no_examples.json": "evidence/restart_20261009/btc_weekly_deepseek_no_examples_20261208/completion.json",
    "evidence/deepseek_integer.json": "evidence/restart_20261009/btc_weekly_deepseek_required_integer_20261208/completion.json",
    "evidence/development.json": "evidence/restart_20261009/btc_weekly_development_20261208/completion.json",
    "evidence/reproduction.json": "evidence/restart_20261009/btc_weekly_first_draft_reproduction_20261208/verification.json",
}

IMPORTS = {
    "import baselines": "import btc_weekly_baselines as baselines",
    "import llm": "import btc_weekly_llm as llm",
    "import scoring": "import btc_weekly_scoring as scoring",
    "import model_runner as runtime": "import btc_validation_expanded_agent as runtime",
    "from kalman import ": "from btc_validation_kalman import ",
    "from baselines import ": "from btc_weekly_baselines import ",
    "from scoring import ": "from btc_weekly_scoring import "
}


def archived_source(raw):
    if raw.startswith(b"# "):
        raw = raw.partition(b"\n")[2]
    for current, original in IMPORTS.items():
        raw = raw.replace(current.encode(), original.encode())
    for current, original in ARCHIVE_PATHS.items():
        if current.startswith("code/"):
            current, original = Path(current).name, Path(original).name
        raw = raw.replace(f'"{current}"'.encode(), f'"{original}"'.encode())
    return raw
