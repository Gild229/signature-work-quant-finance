"""Check archived numerical provenance and the prediction domain on artificial data."""

import argparse
import ast
import importlib.util
import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import numpy as np


FUNCTIONS = ("kalman_predict_state", "stable_matrix_solve", "kalman_measurement_update")


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def definitions(path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {node.name: ast.dump(node, include_attributes=False) for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project", type=Path, required=True)
    ap.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    provenance_file = args.project / "evidence/local_sources.json"
    provenance = json.loads(provenance_file.read_text(encoding="utf-8"))
    snapshot_spec, = [x for x in provenance["sources"] if Path(x["snapshot_path"]).name == "kalman_price_volume_model.py"]
    original = args.project / snapshot_spec["snapshot_path"]
    kernel = args.project / "src/user_kalman_kernel.py"
    if digest(original) != snapshot_spec["sha256"] or digest(kernel) != provenance["kernel_sha256"]:
        raise ValueError("Kernel or source differs from the recorded snapshot")
    source_defs, kernel_defs = definitions(original), definitions(kernel)
    if set(source_defs) != set(FUNCTIONS) or source_defs != kernel_defs:
        raise ValueError("Portable definitions differ from their pinned source")

    spec = importlib.util.spec_from_file_location("verified_kernel", kernel)
    model = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(model)
    # This is a two-point algebra example, not a research model configuration.
    train_x = np.array([[1., 0.], [1., 1.]])
    train_y = np.array([0., 1.])
    new_x = np.array([[1., -1.], [1., 2.]])
    before, covariance = model.kalman_predict_state(np.zeros(2), np.eye(2)*10., .05)
    posterior, posterior_cov = model.kalman_measurement_update(before, covariance, train_x, train_y, .01)
    raw = new_x @ posterior
    if not (np.isfinite(raw).all() and raw[0] < 0. and raw[1] > 1.):
        raise ValueError("Artificial extrapolation did not demonstrate the expected domain")
    if not (np.allclose(posterior_cov, posterior_cov.T) and np.linalg.eigvalsh(posterior_cov).min() > 0.):
        raise ValueError("Unexpected covariance in the artificial fixture")
    report={
        "recorded_utc":datetime.now(UTC).isoformat(),
        "role":"Private source-identity audit and artificial numerical boundary case",
        "upstream_archive_commit":provenance["upstream_git_commit"],
        "private_source_sha256":snapshot_spec["sha256"], "portable_kernel_sha256":provenance["kernel_sha256"],
        "ast_equal_functions":list(FUNCTIONS),"numpy_version":np.__version__,
        "artificial_input_x":train_x.tolist(),"artificial_input_y":train_y.tolist(),
        "artificial_extrapolation_x":new_x.tolist(),"artificial_raw_prediction":raw.tolist(),
        "interpretation":"Changing a continuous response to binary values does not bound the original Gaussian-linear forecast to [0,1].",
        "scope": ["This verifies three numerical functions against a stored private snapshot. It does not certify identity with the original current filesystem or the full production pipeline.",
                  "No real observations or label values were used. No probability map, binary state observation model, parameter choices or input features were selected for the study.",
                  "The experimental role and redistribution permissions for the original source remain separate review items."]
    }
    with args.output.open("x",encoding="utf-8") as f:
        json.dump(report,f,indent=2,allow_nan=False)
        f.write("\n")
    print(json.dumps(report,indent=2))


if __name__=="__main__":
    main()
