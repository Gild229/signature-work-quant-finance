"""Exercise the matched Kalman replay with artificial inputs and no calibration fit."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sys
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import numpy as np


DEFAULT_KERNEL = Path("/Users/lyc1z/Documents/ChatGPT/SW/src/user_kalman_kernel.py")
PINNED_KERNEL_SHA256 = "0ae1a86661c17e1561c2fb79801535043cdc4e6db9b3c96e0c62ae476e5359cf"


def load_runner():
    path = Path(__file__).with_name("28_replay_matched_kalman.py")
    spec = importlib.util.spec_from_file_location("matched_kalman_replay", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def utc(hour):
    return datetime(2024, 1, 1, hour, tzinfo=UTC).isoformat()


class Fixture:
    def __init__(self, module, kernel):
        self.module = module
        self.kernel = kernel

    def replay(self, beta=None, covariance=None, calibrated_before_utc="2023-12-31T23:00:00+00:00"):
        beta = [0.25] if beta is None else beta
        covariance = [[4.0]] if covariance is None else covariance
        settings = self.module.Settings(
            feature_names=[f"feature_{index}" for index in range(len(beta))],
            initial_beta=beta,
            initial_covariance=covariance,
            observation_variance=4.0,
            robust_update=False,
            robust_z_threshold=2.75,
            min_robust_weight=0.20,
            calibrated_before_utc=calibrated_before_utc,
        )
        return self.module.Replay(settings, self.kernel, PINNED_KERNEL_SHA256)

    def decision(self, group, cutoff, earliest_outcome, ids=None, features=None, feature_names=None):
        features = [[1.0]] if features is None else features
        if feature_names is None:
            feature_names = tuple(f"feature_{index}" for index in range(len(features[0])))
        return self.module.Decision(
            event_group=group,
            dependence_group=f"cluster-{group}",
            cutoff_utc=utc(cutoff),
            outcome_not_before_utc=utc(earliest_outcome),
            condition_ids=[f"{group}-1"] if ids is None else ids,
            features=features,
            feature_names=feature_names,
        )

    def release(self, group, available, observations, ids=None, weights=None, process_variance=0.0):
        return self.module.Release(
            event_group=group,
            available_at_utc=utc(available),
            evidence_basis="synthetic_fixture",
            evidence_sha256=hashlib.sha256(f"fixture:{group}:{available}".encode()).hexdigest(),
            condition_ids=[f"{group}-1"] if ids is None else ids,
            observations=observations,
            sample_weights=[1.0] * len(observations) if weights is None else weights,
            process_variance=process_variance,
        )


def equal(actual, expected):
    np.testing.assert_allclose(actual, expected, rtol=1e-7, atol=1e-8)


def updates(result):
    return [entry["event_group"] for entry in result["updates"]]


def rejects(action):
    try:
        action()
    except ValueError:
        return
    raise AssertionError("Invalid input did not raise ValueError")


def check_scalar(fixture):
    replay = fixture.replay()
    first = replay.forecast(fixture.decision("A", 1, 2))
    equal(first["fixed_scores"], [0.25])
    equal(first["online_scores"], [0.25])
    result = replay.forecast(fixture.decision("B", 4, 5), [fixture.release("A", 3, [1.0])])
    assert updates(result) == ["A"]
    assert result["event_group"] == "B"
    assert list(result["condition_ids"]) == ["B-1"]
    assert result["decision_time_utc"] == utc(4)
    equal(result["fixed_scores"], [0.25])
    equal(result["state_beta"], [0.625])
    equal(result["state_covariance"], [[2.0]])
    equal(result["online_scores"], [0.625])


def check_no_label_delay_and_tie(fixture):
    replay = fixture.replay()
    replay.forecast(fixture.decision("slow", 1, 2))
    waiting = replay.forecast(fixture.decision("fast", 2, 3))
    assert updates(waiting) == []
    equal(waiting["fixed_scores"], waiting["online_scores"])

    fast = fixture.release("fast", 4, [0.0])
    slow = fixture.release("slow", 6, [1.0])
    rejects(lambda: replay.forecast(fixture.decision("early", 4, 5), [fast]))
    early = replay.forecast(fixture.decision("early", 4, 5))
    assert updates(early) == []
    equal(early["online_scores"], [0.25])
    rejects(lambda: replay.forecast(fixture.decision("middle", 5, 6), [slow]))
    middle = replay.forecast(fixture.decision("middle", 5, 6), [fast])
    assert updates(middle) == ["fast"]
    equal(middle["online_scores"], [0.125])
    late = replay.forecast(fixture.decision("late", 7, 8), [slow])
    assert updates(late) == ["slow"]
    equal(late["online_scores"], [5 / 12])
    equal(middle["online_scores"], [0.125])
    equal(early["online_scores"], [0.25])
    rejects(lambda: replay.forecast(fixture.decision("again", 8, 9), [slow]))
    again = replay.forecast(fixture.decision("again", 8, 9))
    assert updates(again) == []
    equal(again["online_scores"], late["online_scores"])


def check_complete_group_and_row_alignment(fixture):
    def run(permuted):
        replay = fixture.replay(beta=[0.15, -0.20], covariance=[[2.0, 0.3], [0.3, 3.0]])
        swapped = fixture.decision("A", 1, 2, ["one", "two"], [[2.0, 1.0], [-1.0, 2.0]],
                                   ("feature_1", "feature_0"))
        rejects(lambda: replay.forecast(swapped))
        first = fixture.decision("A", 1, 2, ["one", "two"], [[1.0, 2.0], [2.0, -1.0]])
        replay.forecast(first)
        later = fixture.decision("B", 4, 5, ["b1", "b2"], [[1.0, 0.0], [0.0, 1.0]])
        for bad_ids in (["one"], ["one", "one"], ["one", "extra"]):
            bad = fixture.release("A", 3, [0.0] * len(bad_ids), bad_ids)
            rejects(lambda: replay.forecast(later, [bad]))
        ids, observations, weights = (["two", "one"], [1.0, 0.0], [2.5, 1.0]) if permuted else (
            ["one", "two"], [0.0, 1.0], [1.0, 2.5]
        )
        return replay.forecast(later, [fixture.release("A", 3, observations, ids, weights)])

    ordered, reversed_rows = run(False), run(True)
    assert updates(ordered) == updates(reversed_rows) == ["A"]
    for field in ("state_beta", "state_covariance", "online_scores"):
        equal(ordered[field], reversed_rows[field])
    equal(ordered["fixed_scores"], [0.15, -0.20])


def check_supplied_release_order(fixture):
    def run(reverse):
        replay = fixture.replay()
        replay.forecast(fixture.decision("A", 1, 3))
        replay.forecast(fixture.decision("B", 2, 4))
        ordered = [fixture.release("A", 5, [0.0], process_variance=1.0),
                   fixture.release("B", 5, [1.0], process_variance=3.0)]
        if reverse:
            ordered.reverse()
        return replay.forecast(fixture.decision("C", 6, 7), ordered)

    forward, reversed_groups = run(False), run(True)
    assert updates(forward) == ["A", "B"]
    assert updates(reversed_groups) == ["B", "A"]
    equal(forward["online_scores"], [51 / 83])
    equal(reversed_groups["online_scores"], [32 / 83])
    equal(forward["fixed_scores"], reversed_groups["fixed_scores"])


def check_copy_and_transaction(fixture):
    beta, covariance = [0.25], [[4.0]]
    replay = fixture.replay(beta, covariance)
    beta[0], covariance[0][0] = 9.0, 1.0
    ids, features = ["A-1"], [[1.0]]
    first = replay.forecast(fixture.decision("A", 1, 2, ids, features))
    first_snapshot = deepcopy(first)
    ids[0], features[0][0] = "tampered", 100.0
    equal(first["fixed_scores"], [0.25])
    replay.forecast(fixture.decision("B", 2, 3, ["b1", "b2"], [[1.0], [2.0]]))
    valid = fixture.release("A", 3, [1.0])
    partial = fixture.release("B", 4, [0.0], ["b1"])
    later = fixture.decision("C", 5, 6)
    rejects(lambda: replay.forecast(later, [valid, partial]))
    result = replay.forecast(later, [valid])
    assert updates(result) == ["A"]
    equal(result["state_beta"], [0.625])
    equal(result["state_covariance"], [[2.0]])
    equal(first["state_beta"], first_snapshot["state_beta"])
    equal(first["state_covariance"], first_snapshot["state_covariance"])
    assert list(first["condition_ids"]) == list(first_snapshot["condition_ids"]) == ["A-1"]


def check_source_and_calibration_rejections(fixture):
    replay = fixture.replay(calibrated_before_utc=utc(1))
    rejects(lambda: replay.forecast(fixture.decision("A", 1, 2)))
    replay.forecast(fixture.decision("A", 2, 4))
    later = fixture.decision("B", 6, 7)
    rejects(lambda: replay.forecast(later, [fixture.release("unknown", 5, [1.0])]))
    rejects(lambda: replay.forecast(later, [fixture.release("A", 3, [1.0])]))
    release = fixture.release("A", 5, [1.0])
    rejects(lambda: replay.forecast(later, [release, release]))
    result = replay.forecast(later, [release])
    assert updates(result) == ["A"]
    equal(result["online_scores"], [0.625])


def check_numerical_failure_rollback(fixture):
    replay = fixture.replay()
    replay.forecast(fixture.decision("A", 1, 2))
    replay.forecast(fixture.decision("B", 2, 3))
    ready = [fixture.release("A", 4, [1.0]), fixture.release("B", 4, [0.0])]
    final = fixture.decision("C", 5, 6)
    original_update = replay._kernel.kalman_measurement_update
    with patch.object(replay._kernel, "kalman_measurement_update") as update:
        def fail_second(*args, **kwargs):
            if update.call_count == 2:
                raise np.linalg.LinAlgError("artificial second-update failure")
            return original_update(*args, **kwargs)

        update.side_effect = fail_second
        try:
            replay.forecast(final, ready)
        except np.linalg.LinAlgError:
            assert update.call_count == 2
        else:
            raise AssertionError("Artificial second-update failure was not propagated")

    retried = replay.forecast(final, ready)
    assert updates(retried) == ["A", "B"]
    equal(retried["state_beta"], [5 / 12])
    equal(retried["fixed_scores"], [0.25])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel", type=Path, default=DEFAULT_KERNEL)
    parser.add_argument("--output", type=Path, required=True, help="New JSON receipt to create on success")
    args = parser.parse_args()
    if args.output.exists():
        parser.error(f"Output already exists: {args.output}")
    kernel = args.kernel.resolve()
    kernel_sha256 = hashlib.sha256(kernel.read_bytes()).hexdigest()
    if kernel_sha256 != PINNED_KERNEL_SHA256:
        parser.error("Kernel digest differs from the archived student kernel")
    fixture = Fixture(load_runner(), kernel)
    checks = (
        check_scalar,
        check_no_label_delay_and_tie,
        check_complete_group_and_row_alignment,
        check_supplied_release_order,
        check_copy_and_transaction,
        check_source_and_calibration_rejections,
        check_numerical_failure_rollback,
    )
    for check in checks:
        check(fixture)
    receipt = {
        "recorded_at_utc": datetime.now(UTC).isoformat(),
        "status": "PASS",
        "scope": "artificial replay checks using supplied coefficients and synthetic outcomes",
        "kernel_sha256": kernel_sha256,
        "checks_passed": [check.__name__ for check in checks],
        "real_model_fits": 0,
        "real_scores": 0,
        "formal_protocol_frozen": False,
    }
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(receipt, output, indent=2, sort_keys=True)
        output.write("\n")
    print(f"Passed {len(checks)} artificial check groups. Receipt: {args.output}")


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    main()
