"""Replay fixed coefficients and arrival-time Kalman updates on identical supplied features."""

from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
import importlib.util
from math import isfinite
from numbers import Real
from pathlib import Path
import re

import numpy as np


SHA256 = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class Settings:
    feature_names: tuple[str, ...]
    initial_beta: np.ndarray
    initial_covariance: np.ndarray
    observation_variance: float
    robust_update: bool
    robust_z_threshold: float
    min_robust_weight: float
    calibrated_before_utc: str


@dataclass(frozen=True)
class Decision:
    event_group: str
    dependence_group: str
    cutoff_utc: str
    outcome_not_before_utc: str
    condition_ids: tuple[str, ...]
    features: np.ndarray
    feature_names: tuple[str, ...]


@dataclass(frozen=True)
class Release:
    event_group: str
    available_at_utc: str
    evidence_basis: str
    evidence_sha256: str
    condition_ids: tuple[str, ...]
    observations: np.ndarray
    sample_weights: np.ndarray | None
    process_variance: float


def utc_stamp(value):
    if not isinstance(value, str):
        raise ValueError("Use an explicit UTC ISO timestamp")
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != UTC.utcoffset(None):
        raise ValueError("Use an explicit UTC ISO timestamp")
    return stamp.astimezone(UTC)


def names(values, label):
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{label} must be a sequence of names")
    try:
        identifiers = tuple(values)
    except TypeError as error:
        raise ValueError(f"{label} must be a sequence of names") from error
    if not identifiers or any(not isinstance(item, str) or not item.strip() for item in identifiers):
        raise ValueError(f"{label} must contain nonempty strings")
    if len(set(identifiers)) != len(identifiers):
        raise ValueError(f"{label} must be unique")
    return identifiers


def numeric_array(values, shape, label):
    data = np.asarray(values)
    if data.shape != shape or data.dtype.kind not in "fiu":
        raise ValueError(f"{label} must have numeric shape {shape}")
    data = np.array(data, dtype=np.float64, copy=True)
    if not np.isfinite(data).all():
        raise ValueError(f"{label} must be finite")
    return data


def covariance(values, terms):
    matrix = numeric_array(values, (terms, terms), "covariance")
    scale = max(1.0, float(np.max(np.abs(matrix))))
    if (not np.allclose(matrix, matrix.T, rtol=0, atol=1e-10 * scale)
            or float(np.linalg.eigvalsh(matrix / scale).min()) < -1e-10):
        raise ValueError("Covariance must be symmetric positive semidefinite")
    return matrix


def finite_real(value):
    return isinstance(value, Real) and not isinstance(value, (bool, np.bool_)) and isfinite(value)


def load_kernel(path, expected_hash):
    if not isinstance(expected_hash, str) or not SHA256.fullmatch(expected_hash):
        raise ValueError("Provide the expected SHA-256 of the archived kernel")
    path = Path(path).resolve()
    source = path.read_bytes()
    if sha256(source).hexdigest() != expected_hash:
        raise ValueError("Archived Kalman kernel differs from the supplied source hash")
    spec = importlib.util.spec_from_file_location("archived_student_kalman_kernel", path)
    if spec is None:
        raise ValueError("The archived kernel must be a Python source file")
    kernel = importlib.util.module_from_spec(spec)
    exec(compile(source, str(path), "exec"), kernel.__dict__)
    if not all(callable(getattr(kernel, function, None)) for function in (
        "kalman_predict_state", "kalman_measurement_update",
    )):
        raise ValueError("The archived source is missing the required Kalman functions")
    return kernel


class Replay:
    """Use externally supplied calibration and update order. Emit unbounded linear scores.

    A released outcome is applied to the current state at admission using an identity
    transition and no control input. The caller supplies variance per admitted batch.
    This wrapper does not reconstruct or smooth a past state, advance on a wall-clock
    schedule, authenticate evidence, fit calibration, or map scores to probabilities.
    """

    def __init__(self, settings, kernel_path, expected_kernel_sha256):
        self.feature_names = names(settings.feature_names, "feature names")
        self._terms = len(self.feature_names)
        self._fixed_beta = numeric_array(settings.initial_beta, (self._terms,), "initial coefficients")
        self._beta = self._fixed_beta.copy()
        self._covariance = covariance(settings.initial_covariance, self._terms)
        self._calibrated_before = utc_stamp(settings.calibrated_before_utc)
        self._last_cutoff = self._calibrated_before
        if (not finite_real(settings.observation_variance) or settings.observation_variance <= 0
                or type(settings.robust_update) is not bool
                or not finite_real(settings.robust_z_threshold) or settings.robust_z_threshold <= 0
                or not finite_real(settings.min_robust_weight) or not 0.01 <= settings.min_robust_weight <= 1):
            raise ValueError("Supply valid observation variance and explicit robust-update settings")
        self._observation_variance = float(settings.observation_variance)
        self._robust_update = settings.robust_update
        self._robust_z_threshold = float(settings.robust_z_threshold)
        self._min_robust_weight = float(settings.min_robust_weight)
        self.kernel_sha256 = expected_kernel_sha256
        self._kernel = load_kernel(kernel_path, expected_kernel_sha256)
        self._issued = {}
        self._dependence_groups = set()
        self._consumed = set()

    def _prepare_release(self, release, cutoff):
        issued = self._issued.get(release.event_group)
        if issued is None:
            raise ValueError("Release must refer to a previously issued event group")
        source_cutoff, earliest, issued_ids, source_features = issued
        available = utc_stamp(release.available_at_utc)
        if not earliest <= available < cutoff:
            raise ValueError("Group outcome must mature and be available strictly before forecast cutoff")
        if (not isinstance(release.evidence_basis, str) or not release.evidence_basis.strip()
                or not isinstance(release.evidence_sha256, str) or not SHA256.fullmatch(release.evidence_sha256)):
            raise ValueError("Each release must carry an availability evidence reference")
        if not finite_real(release.process_variance) or release.process_variance < 0:
            raise ValueError("Supply a nonnegative finite process variance for the batch")

        supplied_ids = names(release.condition_ids, "release condition IDs")
        if set(supplied_ids) != set(issued_ids):
            raise ValueError("A release must contain every contract in its issued event group")
        index = {condition: position for position, condition in enumerate(supplied_ids)}
        ordering = [index[condition] for condition in issued_ids]
        observed = numeric_array(release.observations, (len(issued_ids),), "released measurements")[ordering]
        weights = None
        if release.sample_weights is not None:
            weights = numeric_array(release.sample_weights, (len(issued_ids),), "released sample weights")[ordering]
            if (weights <= 0).any():
                raise ValueError("Sample weights must be positive for all released contracts")
        lineage = {
            "event_group": release.event_group, "source_decision_time_utc": source_cutoff.isoformat(),
            "outcome_not_before_utc": earliest.isoformat(), "available_at_utc": available.isoformat(),
            "evidence_basis": release.evidence_basis, "evidence_sha256": release.evidence_sha256,
            "contracts": len(issued_ids), "process_variance": float(release.process_variance),
            "input_weights_outside_kernel_clip_range": (0 if weights is None else int(
                np.count_nonzero((weights < 0.05) | (weights > 20.0)))),
        }
        return source_features, observed, weights, lineage

    def forecast(self, decision, releases=()):
        """Validate and apply whole releases once, then forecast using the same design rows."""
        group = names((decision.event_group,), "event group")[0]
        dependence = names((decision.dependence_group,), "dependence group")[0]
        cutoff = utc_stamp(decision.cutoff_utc)
        earliest = utc_stamp(decision.outcome_not_before_utc)
        if cutoff <= self._last_cutoff or earliest <= cutoff:
            raise ValueError("Decisions must advance chronologically and precede group outcome maturity")
        if group in self._issued or dependence in self._dependence_groups:
            raise ValueError("Event and dependence groups must each be issued only once")
        if names(decision.feature_names, "decision feature names") != self.feature_names:
            raise ValueError("Decision feature names must match calibration in order and identity")
        conditions = names(decision.condition_ids, "decision condition IDs")
        design = numeric_array(decision.features, (len(conditions), self._terms), "decision features")

        ready = []
        consumed = set(self._consumed)
        for release in releases:
            if release.event_group in consumed:
                raise ValueError("An event outcome cannot be used for two Kalman updates")
            ready.append(self._prepare_release(release, cutoff))
            consumed.add(release.event_group)

        beta = self._beta.copy()
        state_covariance = self._covariance.copy()
        log = []
        for pattern, observation, weights, lineage in ready:
            beta, state_covariance = self._kernel.kalman_predict_state(
                beta, state_covariance, lineage["process_variance"],
            )
            beta, state_covariance = self._kernel.kalman_measurement_update(
                beta, state_covariance, pattern, observation, self._observation_variance,
                sample_weight=weights, robust_update=self._robust_update,
                robust_z_threshold=self._robust_z_threshold, min_robust_weight=self._min_robust_weight,
            )
            beta = numeric_array(beta, (self._terms,), "updated coefficients")
            state_covariance = covariance(state_covariance, self._terms)
            log.append(lineage)

        fixed = numeric_array(design @ self._fixed_beta, (len(conditions),), "fixed scores")
        online = numeric_array(design @ beta, (len(conditions),), "online scores")
        result = {
            "event_group": group, "condition_ids": list(conditions), "decision_time_utc": cutoff.isoformat(),
            "fixed_scores": fixed.tolist(), "online_scores": online.tolist(), "updates": log,
            "state_beta": beta.tolist(), "state_covariance": state_covariance.tolist(),
            "availability_evidence_verified_by_runner": False,
        }
        self._beta, self._covariance = beta, state_covariance
        self._last_cutoff, self._consumed = cutoff, consumed
        self._issued[group] = (cutoff, earliest, conditions, design)
        self._dependence_groups.add(dependence)
        return result
