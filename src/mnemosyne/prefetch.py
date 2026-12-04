"""Anticipatory prefetch: gated speculative retrieval with no cache."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import RetrievalResult


@dataclass(frozen=True, slots=True)
class PrefetchCandidate:
    query: str
    probability: float
    reason: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PrefetchResult:
    candidate: PrefetchCandidate
    executed: bool
    reason: str
    retrieval: RetrievalResult | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["retrieval"] = self.retrieval.to_dict() if self.retrieval else None
        return data


class PredictabilityGate:
    """Blocks speculative retrieval unless confidence and safety allow it."""

    def __init__(self, min_probability: float = 0.65, max_candidates: int = 5):
        if not 0.0 <= min_probability <= 1.0:
            raise ValueError("min_probability must be between 0 and 1")
        self.min_probability = min_probability
        self.max_candidates = max_candidates

    def adaptive_threshold(
        self,
        context_uncertainty: float = 0.0,
        cache_hit_rate: float = 0.5,
    ) -> float:
        """Compute an adaptive predictability threshold based on trajectory uncertainty and cache hit rate.

        Higher context uncertainty increases the threshold to prevent noisy speculative fetches;
        higher cache hit rate lowers the threshold to reward accurate trajectory warming.
        At defaults (context_uncertainty=0.0, cache_hit_rate=0.5), returns self.min_probability.
        """
        u = max(0.0, min(1.0, float(context_uncertainty)))
        h = max(0.0, min(1.0, float(cache_hit_rate)))
        adjusted = self.min_probability + 0.15 * u - 0.15 * (h - 0.5)
        return round(max(0.05, min(0.95, adjusted)), 6)

    def allow(
        self,
        candidate: PrefetchCandidate,
        *,
        context_uncertainty: float | None = None,
        cache_hit_rate: float | None = None,
    ) -> tuple[bool, str]:
        threshold = (
            self.adaptive_threshold(
                0.0 if context_uncertainty is None else context_uncertainty,
                0.5 if cache_hit_rate is None else cache_hit_rate,
            )
            if (context_uncertainty is not None or cache_hit_rate is not None)
            else self.min_probability
        )
        if candidate.probability < threshold:
            return False, "candidate below predictability threshold"
        if not candidate.query.strip():
            return False, "empty query"
        if candidate.metadata.get("requires_network") is True:
            return False, "prefetch cannot perform network side effects"
        return True, "allowed"


class AnticipatoryPrefetcher:
    """Runs gated speculative retrievals; keeps no state, so nothing outlives a forget."""

    def __init__(self, engine: LocalMemoryEngine, gate: PredictabilityGate | None = None):
        self.engine = engine
        self.gate = gate or PredictabilityGate()

    def prefetch(
        self,
        tenant_id: str,
        candidates: list[PrefetchCandidate],
        branch: str = "main",
        access_context: dict[str, Any] | None = None,
    ) -> list[PrefetchResult]:
        selected = set(
            id(candidate)
            for candidate in sorted(candidates, key=lambda item: item.probability, reverse=True)[: self.gate.max_candidates]
        )
        results: list[PrefetchResult] = []
        for candidate in candidates:
            if id(candidate) not in selected:
                results.append(PrefetchResult(candidate, False, "candidate outside prefetch limit"))
                continue
            allowed, reason = self.gate.allow(candidate)
            if not allowed:
                results.append(PrefetchResult(candidate, False, reason))
                continue
            retrieval = self.engine.retrieve(candidate.query, tenant_id, branch=branch, filt=dict(access_context or {}), record_access=False)
            results.append(PrefetchResult(candidate, True, reason, retrieval))
        return results
