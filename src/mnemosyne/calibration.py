"""Conformal calibration for confidence and abstention."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from numbers import Real
from typing import Any


def wilson_bounds(successes: float, total: float, z: float = 1.96) -> tuple[float, float]:
    """Return Wilson bounds for a positive number of binomial observations.

    Callers own the meaning of an empty sample. Runtime learning uses an
    uninformative interval, while evaluation reports an undefined measurement.
    """
    proportion = successes / total
    z_squared = z * z
    denominator = 1 + z_squared / total
    center = (proportion + z_squared / (2 * total)) / denominator
    margin = z * math.sqrt(
        (proportion * (1 - proportion) + z_squared / (4 * total)) / total
    ) / denominator
    return max(0.0, center - margin), min(1.0, center + margin)


@dataclass(slots=True)
class CalibrationSet:
    tenant_id: str
    memory_type: str
    scores: list[float]
    target_coverage: float = 0.9

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class CalibrationExample:
    confidence: float
    correct: bool
    prediction_set_size: int = 1

    @classmethod
    def from_mapping(cls, row: dict[str, Any]) -> "CalibrationExample":
        if "confidence" not in row:
            raise ValueError("calibration example requires confidence")
        if "correct" not in row:
            raise ValueError("calibration example requires correct")
        raw_confidence = row["confidence"]
        if not _is_finite_number(raw_confidence):
            raise ValueError("calibration confidence must be a finite number")
        confidence = max(0.0, min(1.0, float(raw_confidence)))
        correct = row["correct"]
        if type(correct) is not bool:
            raise ValueError("calibration example correct must be a JSON boolean")
        prediction_set_size = int(row.get("prediction_set_size", 1))
        if prediction_set_size < 0:
            raise ValueError("calibration example prediction_set_size must be non-negative")
        return cls(
            confidence=confidence,
            correct=correct,
            prediction_set_size=prediction_set_size,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class CalibrationTuneResult:
    calibration: CalibrationSet
    threshold: float
    metrics: dict[str, Any]
    failures: list[str]

    @property
    def ok(self) -> bool:
        return not self.failures

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "calibration": self.calibration.to_dict(),
            "threshold": self.threshold,
            "metrics": dict(self.metrics),
            "failures": list(self.failures),
        }


def _is_finite_number(value: Any) -> bool:
    """Reject booleans and nonnumeric/nonfinite values before any clipping."""
    if isinstance(value, bool) or not isinstance(value, Real):
        return False
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def _has_valid_calibration(calibration: CalibrationSet) -> bool:
    return (
        isinstance(calibration.scores, (list, tuple))
        and bool(calibration.scores)
        and _is_finite_number(calibration.target_coverage)
        and 0.0 <= calibration.target_coverage <= 1.0
        and all(_is_finite_number(score) for score in calibration.scores)
    )


def conformal_threshold(calibration: CalibrationSet) -> float:
    """Return the split-conformal accept threshold for a calibration set.

    Computes the lower ``alpha``-quantile (``alpha = 1 - target_coverage``) of
    the calibration scores so that at least ``target_coverage`` of correctly
    answered memories clear the bar. An empty calibration set returns ``1.0``,
    which makes the system abstain on everything (fail-closed metacognition).
    """
    if not _has_valid_calibration(calibration):
        return 1.0
    bounded = sorted(max(0.0, min(1.0, score)) for score in calibration.scores)
    alpha = 1.0 - calibration.target_coverage
    index = min(len(bounded) - 1, max(0, int((len(bounded) + 1) * alpha) - 1))
    return bounded[index]


def should_abstain(confidence: float, calibration: CalibrationSet, prediction_set_size: int = 1, max_set_size: int = 3) -> bool:
    """Decide whether to abstain rather than answer from this memory.

    Abstains when the conformal prediction set is empty or larger than
    ``max_set_size`` (the evidence is too thin or too ambiguous), or when the
    calibrated ``confidence`` falls below :func:`conformal_threshold`.
    """
    if (
        not _has_valid_calibration(calibration)
        or not _is_finite_number(confidence)
        or type(prediction_set_size) is not int
        or type(max_set_size) is not int
        or prediction_set_size <= 0
        or prediction_set_size > max_set_size
    ):
        return True
    return confidence < conformal_threshold(calibration)


def nonconformity_score(confidence: float) -> float:
    """Conformal nonconformity score for a calibrated confidence.

    Uses ``1 - confidence`` so that a more confident memory is *less*
    nonconforming. This is the per-example score the conformal prediction set is
    thresholded against.
    """
    return 1.0 - max(0.0, min(1.0, confidence))


def conformal_prediction_set(
    scored_labels: list[tuple[str, float]],
    calibration: CalibrationSet,
) -> list[str]:
    """Build the conformal prediction set for one query's candidate labels.

    Keeps every candidate whose :func:`nonconformity_score` is within the
    calibrated quantile — equivalently, whose confidence clears
    :func:`conformal_threshold` — ordered by descending confidence. An empty set
    signals that no candidate is supported strongly enough, so the caller should
    abstain rather than guess.
    """
    if not _has_valid_calibration(calibration):
        return []
    threshold = conformal_threshold(calibration)
    # Compare confidences directly: subtracting them from 1 can round distinct
    # values to the same nonconformity score and admit a below-threshold label.
    chosen = [
        (label, max(0.0, min(1.0, confidence)))
        for label, confidence in scored_labels
        if _is_finite_number(confidence) and max(0.0, min(1.0, confidence)) >= threshold
    ]
    chosen.sort(key=lambda row: row[1], reverse=True)
    return [label for label, _ in chosen]


def conformal_should_abstain(
    scored_labels: list[tuple[str, float]],
    calibration: CalibrationSet,
    max_set_size: int = 3,
) -> bool:
    """Abstain when the computed conformal prediction set is empty or too large.

    Unlike :func:`should_abstain`, which takes a pre-computed prediction-set
    size, this derives the set from the candidate labels via
    :func:`conformal_prediction_set` and abstains when it is empty (evidence too
    thin) or larger than ``max_set_size`` (too ambiguous to answer).
    """
    if type(max_set_size) is not int or max_set_size <= 0:
        return True
    prediction_set = conformal_prediction_set(scored_labels, calibration)
    return not prediction_set or len(prediction_set) > max_set_size


# Confidence fields preserved on retrieval hit metadata for per-example conformal (I8).
CONFIDENCE_METADATA_KEYS = (
    "calibrated_confidence",
    "verbalized_confidence",
    "confidence",
)


def copy_confidence_metadata(source: Mapping[str, Any] | None, dest: dict[str, Any]) -> None:
    """Copy calibrated/verbalized/raw confidence fields into a hit metadata envelope."""
    if not isinstance(source, Mapping):
        return
    for key in CONFIDENCE_METADATA_KEYS:
        if key in source and source[key] is not None:
            dest[key] = source[key]


def example_confidence_from_hit(hit: Any) -> float:
    """Per-example confidence used for conformal nonconformity (I8 / §7 #12).

    Trusted sources only (fail closed against client-forged aliases):

    1. ``metadata["confidence"]`` — server/assertion confidence on projections
    2. retrieval ``score`` as a weak proxy when no explicit confidence

    ``calibrated_confidence`` / ``verbalized_confidence`` from arbitrary evidence
    metadata are *not* used for the conformal accept bar (CWE-345: clients must
    not inflate aliases to bypass abstention). Those fields may still be copied
    onto hit envelopes for explain/display via :func:`copy_confidence_metadata`.
    Non-finite values are rejected.
    """
    meta = getattr(hit, "metadata", None)
    if isinstance(meta, Mapping) and meta.get("confidence") is not None:
        try:
            value = float(meta["confidence"])
        except (TypeError, ValueError):
            value = None
        else:
            if math.isfinite(value):
                return max(0.0, min(1.0, value))
    score = getattr(hit, "score", None)
    if score is not None:
        try:
            value = float(score)
        except (TypeError, ValueError):
            return 0.0
        if math.isfinite(value):
            return max(0.0, min(1.0, value))
    return 0.0


def scored_labels_from_hits(hits: list[Any]) -> list[tuple[str, float]]:
    """Build ``(label, confidence)`` pairs for conformal_prediction_set."""
    labels: list[tuple[str, float]] = []
    for hit in hits:
        label = str(getattr(hit, "id", None) or getattr(hit, "kind", "hit") or "hit")
        labels.append((label, example_confidence_from_hit(hit)))
    return labels


def _hit_has_trusted_confidence(hit: Any) -> bool:
    meta = getattr(hit, "metadata", None)
    if not isinstance(meta, Mapping):
        return False
    if meta.get("confidence") is None:
        return False
    try:
        value = float(meta["confidence"])
    except (TypeError, ValueError):
        return False
    return math.isfinite(value)


def conformal_prediction_set_size_for_hits(
    hits: list[Any],
    *,
    threshold: float,
) -> int:
    """Count hits in the conformal prediction set (I8 / §7 #12).

    * When at least one hit carries trusted ``metadata["confidence"]`` (assertion
      confidence / server-set field), size is the **per-example** count:
      ``confidence >= threshold`` after clipping to ``[0, 1]``.
    * When every hit is score-only (typical raw evidence retrieve), fall back to
      the historical **packet-relative** size
      ``count(score >= max_score * threshold)`` so RRF scores are not treated as
      calibrated confidences (which would empty the set and force abstention).

    Diverge fixtures use explicit confidence metadata to prove the per-example
    path is not identity-equivalent to packet-relative.
    """
    if not hits:
        return 0
    if not any(_hit_has_trusted_confidence(hit) for hit in hits):
        return packet_relative_prediction_set_size(hits, threshold=threshold)
    try:
        bar = max(0.0, min(1.0, float(threshold)))
    except (TypeError, ValueError):
        bar = 1.0
    return sum(
        1
        for hit in hits
        if example_confidence_from_hit(hit) >= bar
    )


def packet_relative_prediction_set_size(
    hits: list[Any],
    *,
    threshold: float,
) -> int:
    """Legacy packet-relative set size (score vs max_score * threshold).

    Kept for diverge fixtures / characterization — retrieve must *not* use this
    after #12; engines call :func:`conformal_prediction_set_size_for_hits`.
    """
    if not hits:
        return 0
    scores = [max(float(getattr(hit, "score", 0.0) or 0.0), 0.0) for hit in hits]
    max_score = max(scores) if scores else 0.0
    if max_score <= 0.0:
        return 0
    try:
        bar = max(0.05, min(0.95, float(threshold)))
    except (TypeError, ValueError):
        bar = 0.05
    cutoff = max_score * bar
    return sum(1 for score in scores if score >= cutoff)


def calibration_examples_from_rows(rows: list[dict[str, Any]]) -> list[CalibrationExample]:
    return [CalibrationExample.from_mapping(row) for row in rows]


def tune_calibration_set(
    *,
    tenant_id: str,
    memory_type: str,
    examples: list[CalibrationExample],
    target_coverage: float = 0.9,
    min_examples: int = 20,
    min_correct: int = 1,
    min_incorrect: int = 1,
    min_empirical_coverage: float | None = None,
    max_false_accept_rate: float = 0.1,
    max_prediction_set_size: int = 3,
) -> CalibrationTuneResult:
    """Fit a calibration set from labelled examples and gate its quality.

    Builds the calibration scores from the correctly answered examples, derives
    the conformal threshold, and validates the resulting accept/abstain policy
    against minimum sample sizes, an empirical-coverage floor, and a
    false-accept ceiling. The returned :class:`CalibrationTuneResult` is
    ``ok`` only when every gate passes, so an under-powered or poorly separated
    calibration set fails closed instead of silently shipping.
    """
    target_coverage = max(0.0, min(1.0, target_coverage))
    min_empirical_coverage = (
        max(0.0, target_coverage - 0.05)
        if min_empirical_coverage is None
        else max(0.0, min(1.0, min_empirical_coverage))
    )
    correct_examples = [example for example in examples if example.correct]
    incorrect_examples = [example for example in examples if not example.correct]
    calibration = CalibrationSet(
        tenant_id=tenant_id,
        memory_type=memory_type,
        scores=[example.confidence for example in correct_examples],
        target_coverage=target_coverage,
    )
    threshold = conformal_threshold(calibration)
    accepted = [
        example
        for example in examples
        if not should_abstain(
            example.confidence,
            calibration,
            prediction_set_size=example.prediction_set_size,
            max_set_size=max_prediction_set_size,
        )
    ]
    accepted_correct = [example for example in accepted if example.correct]
    accepted_incorrect = [example for example in accepted if not example.correct]
    correct_coverage = len(accepted_correct) / len(correct_examples) if correct_examples else 0.0
    false_accept_rate = len(accepted_incorrect) / len(incorrect_examples) if incorrect_examples else 0.0
    abstention_rate = 1.0 - (len(accepted) / len(examples)) if examples else 1.0
    failures: list[str] = []
    if len(examples) < min_examples:
        failures.append(f"example count {len(examples)} is below required minimum {min_examples}")
    if len(correct_examples) < min_correct:
        failures.append(f"correct example count {len(correct_examples)} is below required minimum {min_correct}")
    if len(incorrect_examples) < min_incorrect:
        failures.append(f"incorrect example count {len(incorrect_examples)} is below required minimum {min_incorrect}")
    if correct_coverage < min_empirical_coverage:
        failures.append(
            f"empirical correct coverage {correct_coverage:.6f} is below required minimum {min_empirical_coverage:.6f}"
        )
    if false_accept_rate > max_false_accept_rate:
        failures.append(
            f"false accept rate {false_accept_rate:.6f} exceeds allowed maximum {max_false_accept_rate:.6f}"
        )
    return CalibrationTuneResult(
        calibration=calibration,
        threshold=threshold,
        metrics={
            "examples": len(examples),
            "correct_examples": len(correct_examples),
            "incorrect_examples": len(incorrect_examples),
            "accepted": len(accepted),
            "accepted_correct": len(accepted_correct),
            "accepted_incorrect": len(accepted_incorrect),
            "correct_coverage": correct_coverage,
            "false_accept_rate": false_accept_rate,
            "abstention_rate": abstention_rate,
            "target_coverage": target_coverage,
            "min_empirical_coverage": min_empirical_coverage,
            "max_false_accept_rate": max_false_accept_rate,
            "max_prediction_set_size": max_prediction_set_size,
        },
        failures=failures,
    )


def reality_monitor_confidence(
    *,
    reality_class: str,
    trust_tier: int,
    provenance_count: int,
    explicit_label: bool,
) -> float:
    """Return a conservative confidence for a reality-monitoring label.

    This is label confidence, not answer confidence. Abstention must continue to
    key off the reality class and grounded-evidence signals, not this scalar
    alone. Learned discriminators can replace the scoring policy later, but must
    keep the same calibrated confidence semantics and must pass G0 gates.
    """

    label = reality_class.strip().lower().replace("-", "_")
    score = 0.45
    if label == "evidence_grounded":
        score = 0.70
        if trust_tier <= 0:
            score += 0.15
        if provenance_count > 0:
            score += 0.10
    elif label in {"self_generated", "externally_suggested"}:
        score = 0.70
    elif label == "unknown":
        score = 0.55
    if explicit_label:
        score += 0.05
    return round(max(0.0, min(1.0, score)), 6)


# §26 / blueprint §7 #18 — multi-signal calibrated_confidence fuse (L2 pure).
# Weights pinned by tests/test_calibrated_confidence_fuse.py.
FUSE_WEIGHT_RAW = 0.35
FUSE_WEIGHT_CERTAINTY = 0.20  # (1 - semantic_entropy)
FUSE_WEIGHT_AGREEMENT = 0.20
FUSE_WEIGHT_PROVENANCE = 0.15
FUSE_WEIGHT_FIDELITY = 0.10


def _bounded_unit(value: Any, *, default: float) -> float:
    if value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return max(0.0, min(1.0, number))


def _first_present(mapping: Mapping[str, Any], *keys: str) -> Any:
    """Return the first non-None value among keys (None aliases treated as absent)."""
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _fidelity_from_reality_class(reality_class: str) -> float:
    reality = str(reality_class or "").strip().lower().replace("-", "_")
    if reality in {"grounded", "evidence_grounded"}:
        return 1.0
    if reality in {"self_generated", "externally_suggested"}:
        return 0.2
    if reality == "unknown":
        return 0.4
    return 0.0


def fuse_calibrated_confidence(
    *,
    raw_confidence: float,
    semantic_entropy: float = 0.0,
    retrieval_agreement: float = 1.0,
    provenance_strength: float = 0.0,
    fidelity_score: float = 0.0,
) -> float:
    """Return fused calibrated_confidence in [0, 1]. Pure. Deterministic.

    ENGINE-CONTRACT L2 — engines store/return only; they must not reimplement
    fusion. Missing provenance/fidelity default fail-closed (0.0). Agreement
    defaults to 1.0 (no channel conflict evidence). Entropy defaults to 0.0
    (no uncertainty evidence). Identity alias ``fused == raw`` is *not*
    guaranteed once non-raw signals diverge.
    """
    raw = _bounded_unit(raw_confidence, default=0.0)
    entropy = _bounded_unit(semantic_entropy, default=0.0)
    certainty = 1.0 - entropy
    agreement = _bounded_unit(retrieval_agreement, default=1.0)
    provenance = _bounded_unit(provenance_strength, default=0.0)
    fidelity = _bounded_unit(fidelity_score, default=0.0)
    fused = (
        FUSE_WEIGHT_RAW * raw
        + FUSE_WEIGHT_CERTAINTY * certainty
        + FUSE_WEIGHT_AGREEMENT * agreement
        + FUSE_WEIGHT_PROVENANCE * provenance
        + FUSE_WEIGHT_FIDELITY * fidelity
    )
    return max(0.0, min(1.0, float(fused)))


def explain_calibrated_confidence(
    *,
    raw_confidence: float,
    semantic_entropy: float = 0.0,
    retrieval_agreement: float = 1.0,
    provenance_strength: float = 0.0,
    fidelity_score: float = 0.0,
) -> dict[str, Any]:
    """Attribution companion for fuse_calibrated_confidence (standing/packet)."""
    raw = _bounded_unit(raw_confidence, default=0.0)
    entropy = _bounded_unit(semantic_entropy, default=0.0)
    certainty = 1.0 - entropy
    agreement = _bounded_unit(retrieval_agreement, default=1.0)
    provenance = _bounded_unit(provenance_strength, default=0.0)
    fidelity = _bounded_unit(fidelity_score, default=0.0)
    fused = fuse_calibrated_confidence(
        raw_confidence=raw,
        semantic_entropy=entropy,
        retrieval_agreement=agreement,
        provenance_strength=provenance,
        fidelity_score=fidelity,
    )
    return {
        "calibrated_confidence": fused,
        "raw_confidence": raw,
        "semantic_entropy": entropy,
        "certainty": certainty,
        "retrieval_agreement": agreement,
        "provenance_strength": provenance,
        "fidelity_score": fidelity,
        "weights": {
            "raw": FUSE_WEIGHT_RAW,
            "certainty": FUSE_WEIGHT_CERTAINTY,
            "agreement": FUSE_WEIGHT_AGREEMENT,
            "provenance": FUSE_WEIGHT_PROVENANCE,
            "fidelity": FUSE_WEIGHT_FIDELITY,
        },
    }


def calibrated_confidence_signals_from_hit(
    *,
    metadata: Mapping[str, Any] | None,
    reality_class: str = "",
    trust_tier: int = 5,
) -> dict[str, float]:
    """Collect fuse kwargs from a retrieval hit's metadata envelope (§19/§26)."""
    meta = dict(metadata) if isinstance(metadata, Mapping) else {}
    raw = _first_present(meta, "verbalized_confidence", "confidence", "calibrated_confidence")
    if raw is None:
        raw = 0.0

    entropy = _first_present(meta, "semantic_entropy", "entropy")
    if entropy is None:
        entropy = 0.0

    agreement = _first_present(meta, "retrieval_agreement", "channel_agreement")
    if agreement is None:
        activation = meta.get("activation")
        if isinstance(activation, Mapping) and activation.get("score") is not None:
            agreement = activation.get("score")
        else:
            agreement = 1.0

    # Prefer explicit key when non-None; else independent_corroboration; else trust tier.
    provenance = _first_present(meta, "provenance_strength")
    if provenance is None:
        ic = meta.get("independent_corroboration")
        if isinstance(ic, Mapping) and ic.get("independent_corroboration_weight") is not None:
            provenance = ic.get("independent_corroboration_weight")
        else:
            try:
                tier = int(trust_tier)
            except (TypeError, ValueError):
                tier = 5
            # trust_tier 0 is strongest external; map to provenance strength [0,1]
            provenance = max(0.0, min(1.0, 1.0 - (tier / 5.0)))

    fidelity = _first_present(meta, "fidelity", "fidelity_score")
    if fidelity is None:
        lifecycle = meta.get("lifecycle")
        if isinstance(lifecycle, Mapping) and lifecycle.get("fidelity_score") is not None:
            fidelity = lifecycle.get("fidelity_score")
        if fidelity is None:
            fidelity = _fidelity_from_reality_class(
                reality_class or str(meta.get("reality_class") or "")
            )

    return {
        "raw_confidence": _bounded_unit(raw, default=0.0),
        "semantic_entropy": _bounded_unit(entropy, default=0.0),
        "retrieval_agreement": _bounded_unit(agreement, default=1.0),
        "provenance_strength": _bounded_unit(provenance, default=0.0),
        "fidelity_score": _bounded_unit(fidelity, default=0.0),
    }


def fuse_calibrated_confidence_from_hit(
    *,
    metadata: Mapping[str, Any] | None,
    reality_class: str = "",
    trust_tier: int = 5,
) -> float:
    """Standing-path helper: collect hit signals then fuse (shared Local/Postgres)."""
    signals = calibrated_confidence_signals_from_hit(
        metadata=metadata,
        reality_class=reality_class,
        trust_tier=trust_tier,
    )
    return fuse_calibrated_confidence(**signals)


@dataclass(slots=True, frozen=True)
class IsotonicCalibrator:
    """Pure-Python Pool-Adjacent-Violators (PAV) monotone probability calibrator.

    Maps raw monotone confidence scores in ``[0, 1]`` to calibrated probabilities
    with piecewise-linear interpolation between non-decreasing PAV knots.
    """

    knots_x: tuple[float, ...]
    knots_y: tuple[float, ...]

    def __post_init__(self) -> None:
        if not self.knots_x or len(self.knots_x) != len(self.knots_y):
            raise ValueError("isotonic knots must be nonempty and aligned")
        if not all(_is_finite_number(v) and 0 <= v <= 1 for v in (*self.knots_x, *self.knots_y)):
            raise ValueError("isotonic knots must be finite probabilities")
        if any(a > b for a, b in zip(self.knots_y, self.knots_y[1:])):
            raise ValueError("isotonic probability knots must be nondecreasing")
        # Validate raw values before coercion; distinct real coordinates may
        # collapse to the same float, so check ordering after normalization too.
        xs = tuple(float(value) for value in self.knots_x)
        ys = tuple(float(value) for value in self.knots_y)
        if any(a >= b for a, b in zip(xs, xs[1:])):
            raise ValueError("isotonic score knots must be strictly increasing")
        if any(a > b for a, b in zip(ys, ys[1:])):
            raise ValueError("isotonic probability knots must be nondecreasing")
        object.__setattr__(self, "knots_x", xs)
        object.__setattr__(self, "knots_y", ys)

    @classmethod
    def fit(cls, scores: list[float], outcomes: list[bool]) -> "IsotonicCalibrator":
        if len(scores) != len(outcomes) or not scores:
            raise ValueError("isotonic fitting requires nonempty aligned observations")
        if not all(_is_finite_number(score) for score in scores):
            raise ValueError("isotonic scores must be finite numbers")
        if not all(type(outcome) is bool for outcome in outcomes):
            raise ValueError("isotonic outcomes must be verified booleans")
        paired = sorted(
            (max(0.0, min(1.0, float(s))), 1.0 if y else 0.0)
            for s, y in zip(scores, outcomes, strict=True)
        )
        # Aggregate ties BEFORE PAV: the same score cannot acquire different
        # probabilities just because sorting places failures before successes.
        grouped: list[list[float]] = []
        for x, y in paired:
            if grouped and grouped[-1][0] == x:
                grouped[-1][1] += y
                grouped[-1][2] += 1
            else:
                grouped.append([x, y, 1.0])
        # Blocks contain [first group index, last group index, sum_y, count].
        blocks: list[list[Any]] = []
        for index, (_, sum_y, count) in enumerate(grouped):
            blocks.append([index, index, sum_y, count])
            while len(blocks) >= 2:
                previous, current = blocks[-2:]
                if previous[2] / previous[3] <= current[2] / current[3]:
                    break
                blocks.pop()
                previous[1] = current[1]
                previous[2] += current[2]
                previous[3] += current[3]
        xs: list[float] = []
        ys: list[float] = []
        for start, end, sum_y, count in blocks:
            # Preserve both ends of a pooled interval. A midpoint-only knot
            # would interpolate different fitted values inside the same block.
            for index in range(start, end + 1):
                xs.append(grouped[index][0])
                ys.append(sum_y / count)
        return cls(knots_x=tuple(xs), knots_y=tuple(ys))

    def predict(self, score: float) -> float:
        if not _is_finite_number(score):
            raise ValueError("isotonic prediction requires a finite numeric score")
        x = max(0.0, min(1.0, float(score)))
        if x <= self.knots_x[0]:
            return self.knots_y[0]
        if x >= self.knots_x[-1]:
            return self.knots_y[-1]
        for i in range(len(self.knots_x) - 1):
            x0, x1 = self.knots_x[i], self.knots_x[i + 1]
            y0, y1 = self.knots_y[i], self.knots_y[i + 1]
            if x0 <= x <= x1:
                if x == x1:
                    return y1
                # Validated distinct knots can be arbitrarily close. Averaging
                # near-equal coordinates changes exact fitted endpoint values.
                t = (x - x0) / (x1 - x0)
                return max(0.0, min(1.0, y0 + t * (y1 - y0)))
        return self.knots_y[-1]

    def to_dict(self) -> dict[str, Any]:
        return {"knots_x": list(self.knots_x), "knots_y": list(self.knots_y)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "IsotonicCalibrator":
        if not isinstance(data, Mapping):
            raise ValueError("isotonic calibration must be an object")
        xs, ys = data.get("knots_x"), data.get("knots_y")
        if not isinstance(xs, (list, tuple)) or not isinstance(ys, (list, tuple)):
            raise ValueError("isotonic calibration requires both knot arrays")
        return cls(knots_x=tuple(xs), knots_y=tuple(ys))


def calibrate_retrieval_decision_confidence(
    evidence_quality: float,
    query_support_score: float,
    *,
    support_threshold: float = 2.0 / 3.0,
    top_score_strength: float = 1.0,
) -> float:
    """Return calibrated decision confidence for multi-hit retrieval packets.

    Replaces the uncalibrated ``* 1.48`` heuristic cliff with a smooth, monotone
    mapping aligned to empirical accuracy on supported answers and empirical
    specificity/precision on low-support abstentions:
    - Supported queries (``query_support_score >= support_threshold``): scales smoothly
      with ``evidence_quality``, excess query-term coverage, and absolute top-hit score
      strength without saturating weak matches at 0.96+.
    - Low-support abstained queries (``query_support_score < support_threshold``):
      confidence in the abstention decision increases monotonically as support drops
      further below ``support_threshold`` (clearer out-of-domain signal), rather than
      peaking right at the ambiguous boundary.
    """
    eq = _bounded_unit(evidence_quality, default=0.0)
    qs = _bounded_unit(query_support_score, default=0.0)
    strength = _bounded_unit(top_score_strength, default=1.0)
    thresh = max(0.05, min(0.95, float(support_threshold)))

    if qs < thresh:
        # Decision = abstain. Clearer lack of support -> higher confidence in abstaining;
        # borderline support near threshold -> lower confidence (~0.78-0.84).
        abstain_clarity = 1.0 - (qs / thresh)
        calibrated = eq * (1.28 + 0.14 * abstain_clarity)
        return max(0.0, min(0.91, calibrated))

    support_excess = (qs - thresh) / max(1.0 - thresh, 0.01)
    # Smooth monotone scaling (replaces fixed 1.48x overconfidence multiplier)
    multiplier = 1.21 + 0.10 * support_excess + 0.04 * strength
    return max(0.0, min(0.91, eq * multiplier))


def _is_neural_rerank_metadata(metadata: Mapping[str, Any] | None) -> bool:
    """Return True when hit metadata carries neural cross-encoder/reranker provenance."""
    if not isinstance(metadata, Mapping):
        return False
    if "rerank_is_neural" in metadata:
        return metadata.get("rerank_is_neural") is True
    return metadata.get("reranker") == "http-reranker"


def _derive_neural_logit(val: float) -> float:
    """Convert a [0, 1] neural probability/similarity score into a clamped logit."""
    if val < 0.0 or val > 1.0:
        return val
    if val <= 1e-17:
        return -40.0
    if val >= 1.0 - 1e-16:
        return 40.0
    return max(-40.0, min(40.0, math.log(val / (1.0 - val))))


def resolve_neural_rerank_logit(
    metadata: Mapping[str, Any] | None, *, hit_score: Any = None
) -> float | None:
    """Resolve a finite neural cross-encoder logit from hit metadata or score."""
    if not _is_neural_rerank_metadata(metadata):
        return None
    assert metadata is not None
    score_kind = str(metadata.get("rerank_score_kind") or "similarity").strip().lower()
    if score_kind != "logit":
        return None
    raw_present = "rerank_raw_score" in metadata and metadata["rerank_raw_score"] is not None
    if raw_present:
        raw_val = metadata["rerank_raw_score"]
        return float(raw_val) if _is_finite_number(raw_val) else None
    sim_present = "rerank_score" in metadata and metadata["rerank_score"] is not None
    if sim_present:
        sim_val = metadata["rerank_score"]
        return _derive_neural_logit(float(sim_val)) if _is_finite_number(sim_val) else None
    if hit_score is not None and _is_finite_number(hit_score):
        return _derive_neural_logit(float(hit_score))
    return None


def neural_rerank_margin_signal(hits: Sequence[Any]) -> dict[str, Any]:
    """Extract finite/non-finite neural reranker logit & similarity margin signals from top hits."""
    has_neural = False
    has_nonfinite = False
    logits: list[float] = []
    sims: list[float] = []
    raws: list[float] = []
    observed_kinds: list[str] = []

    for hit in hits[:5]:
        meta = getattr(hit, "metadata", None)
        if not isinstance(meta, Mapping) or not _is_neural_rerank_metadata(meta):
            continue
        has_neural = True
        score_kind = str(meta.get("rerank_score_kind") or "similarity").strip().lower()
        observed_kinds.append(score_kind)

        raw_present = "rerank_raw_score" in meta and meta["rerank_raw_score"] is not None
        if raw_present:
            raw_val = meta["rerank_raw_score"]
            if not _is_finite_number(raw_val):
                has_nonfinite = True
            else:
                if score_kind == "logit":
                    logits.append(float(raw_val))
                else:
                    raws.append(float(raw_val))

        sim_present = "rerank_score" in meta and meta["rerank_score"] is not None
        if sim_present:
            sim_val = meta["rerank_score"]
            if not _is_finite_number(sim_val):
                has_nonfinite = True
            elif score_kind != "logit":
                sims.append(float(sim_val))
            elif not raw_present:
                logits.append(_derive_neural_logit(float(sim_val)))

        hit_score = getattr(hit, "score", None)
        if hit_score is not None and not _is_finite_number(hit_score):
            has_nonfinite = True
        elif (
            not raw_present
            and not sim_present
            and hit_score is not None
            and _is_finite_number(hit_score)
        ):
            if score_kind == "logit":
                logits.append(_derive_neural_logit(float(hit_score)))
            else:
                sims.append(float(hit_score))

    resolved_kind = (
        "logit"
        if logits or ("logit" in observed_kinds and not sims)
        else ("similarity" if observed_kinds else None)
    )
    top_logit = max(logits[:3]) if logits else None
    p_ce = (
        1.0 / (1.0 + math.exp(-max(-40.0, min(40.0, top_logit))))
        if top_logit is not None
        else None
    )
    sorted_logits = sorted(logits, reverse=True)
    margin = (
        (sorted_logits[0] - sorted_logits[1])
        if len(sorted_logits) >= 2
        else (sorted_logits[0] if sorted_logits else None)
    )
    top_sim = max(sims[:3]) if sims else None
    top_raw = max(raws[:3]) if raws else None

    return {
        "has_neural": has_neural,
        "has_nonfinite": has_nonfinite,
        "score_kind": resolved_kind,
        "top_logit": top_logit,
        "p_ce": p_ce,
        "margin": margin,
        "top_sim": top_sim,
        "top_raw": top_raw,
    }


def calibrate_neural_margin_confidence(
    hits: Sequence[Any],
    *,
    base_confidence: float,
    isotonic_calibrator: IsotonicCalibrator | None = None,
) -> tuple[float, dict[str, Any]]:
    """Fail closed on non-finite neural scores and cap negative-margin neural hits without inflating positives."""
    base = _bounded_unit(base_confidence, default=0.0)
    signal = neural_rerank_margin_signal(hits)
    if signal["has_nonfinite"]:
        return 0.0, {**signal, "calibrated_applied": True, "reason": "nonfinite_neural_score"}
    if not signal["has_neural"]:
        return base, {**signal, "calibrated_applied": False}

    if signal["score_kind"] == "logit" and signal["top_logit"] is not None:
        top_logit = float(signal["top_logit"])
        if top_logit < 0.0:
            p_ce = float(signal["p_ce"])
            p_cal = isotonic_calibrator.predict(p_ce) if isotonic_calibrator is not None else p_ce
            capped = min(base, max(0.0, min(1.0, 0.85 * p_cal)))
            return capped, {
                **signal,
                "p_cal": p_cal,
                "calibrated_applied": True,
                "reason": "negative_logit",
            }
    elif signal["score_kind"] != "logit" and signal["top_sim"] is not None:
        top_sim = float(signal["top_sim"])
        top_raw = signal["top_raw"]
        if top_sim < 0.35 or (top_raw is not None and float(top_raw) < 0.0):
            p_raw = max(0.0, min(1.0, top_sim))
            p_cal = isotonic_calibrator.predict(p_raw) if isotonic_calibrator is not None else p_raw
            capped = min(base, max(0.0, min(1.0, 0.85 * p_cal)))
            return capped, {
                **signal,
                "p_cal": p_cal,
                "calibrated_applied": True,
                "reason": "negative_similarity_margin",
            }

    return base, {**signal, "calibrated_applied": False}


def fit_isotonic_calibrator_from_examples(
    examples: Sequence[CalibrationExample | Mapping[str, Any]],
) -> IsotonicCalibrator:
    """Fit an IsotonicCalibrator from validated CalibrationExample rows or mappings."""
    parsed = [
        ex if isinstance(ex, CalibrationExample) else CalibrationExample.from_mapping(dict(ex))
        for ex in examples
    ]
    if not parsed:
        raise ValueError("isotonic fitting requires at least one calibration example")
    return IsotonicCalibrator.fit(
        [ex.confidence for ex in parsed],
        [ex.correct for ex in parsed],
    )



