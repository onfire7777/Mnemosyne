"""Tested-outcome posteriors and conservative causal contrasts."""

from __future__ import annotations

import math
import random
from dataclasses import dataclass

from types import SimpleNamespace

from mnemosyne.calibration import wilson_bounds


def wilson_interval(successes: float, total: float):
    if total <= 0:
        return SimpleNamespace(low=0.0, high=1.0)
    low, high = wilson_bounds(successes, total)
    return SimpleNamespace(low=low, high=high)


@dataclass
class Posterior:
    alpha: float = 1.0
    beta: float = 1.0
    n: float = 0.0

    def update(self, probability: float, weight: float = 1.0) -> None:
        if (
            not all(math.isfinite(v) for v in (probability, weight))
            or not 0 <= probability <= 1
            or weight < 0
        ):
            raise ValueError(
                "posterior updates require a probability and nonnegative finite weight"
            )
        self.alpha += probability * weight
        self.beta += (1 - probability) * weight
        self.n += weight

    @property
    def mean(self) -> float:
        return self.alpha / (self.alpha + self.beta)

    @property
    def variance(self) -> float:
        total = self.alpha + self.beta
        return self.alpha * self.beta / (total * total * (total + 1))

    @property
    def lower_bound(self) -> float:
        return wilson_interval(self.alpha - 1, self.n).low if self.n else 0.0

    def confidence_fields(self):
        lower = self.lower_bound
        return {"confidence": self.mean, "lower_bound": lower, "low_confidence": lower < 0.8}

    def to_dict(self) -> dict:
        return {"alpha": self.alpha, "beta": self.beta, "n": self.n}

    @classmethod
    def from_dict(cls, value: dict | None) -> Posterior:
        if not value:
            return cls()
        return cls(value.get("alpha", 1.0), value.get("beta", 1.0), value.get("n", 0.0))


def prob_better(
    candidate: Posterior, incumbent: Posterior, samples: int = 2048
) -> float:
    rng = random.Random(0)
    return (
        sum(
            rng.betavariate(candidate.alpha, candidate.beta)
            > rng.betavariate(incumbent.alpha, incumbent.beta)
            for _ in range(samples)
        )
        / samples
    )


def contingency_lower_bound(
    served_successes: float,
    served_n: int,
    control_successes: float,
    control_n: int,
    minimum: int = 8,
) -> float | None:
    if min(served_n, control_n) < minimum:
        return None
    return (
        wilson_interval(served_successes, served_n).low
        - wilson_interval(control_successes, control_n).high
    )


def trial_bound(counts: dict, direction: str, minimum: int = 8) -> float | None:
    first, second = ("control", "served") if direction == "harmful" else ("served", "control")
    return contingency_lower_bound(
        counts[first + "_successes"], counts[first + "_n"],
        counts[second + "_successes"], counts[second + "_n"], minimum=minimum,
    )
