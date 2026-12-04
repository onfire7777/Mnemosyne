"""Metric primitives for the §33 evaluation harness.

Pure functions over parsed CLI output, sharing the runtime's numerical Wilson
kernel. Implements exactly the measurement set named in blueprint §33 / §16:

  * recall@k, nDCG@k                          (FR-3 retrieval quality)
  * P50/P95/P99 latency                       (§16 fast-path SLO)
  * Expected Calibration Error (ECE)          (§16 ECE ≤ 0.05, FR-6)
  * answer-quality lift vs full context       (§16 G2: +15% at ≤10% tokens)
  * block rate                                (§16 G7 poison resistance ≥95%)

Plus the methodology guardrail the blueprint explicitly mandates — **confidence
intervals** — because "most deltas are within noise" (§33). We provide:
  * Wilson score interval for proportions (recall, block-rate, accuracy)
  * Bootstrap percentile interval for means / nDCG / latency percentiles
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

from mnemosyne.calibration import wilson_bounds


# --------------------------------------------------------------------------- #
# Retrieval metrics
# --------------------------------------------------------------------------- #
def resolve_retrieved_doc_ids(
    hits: Iterable[Mapping[str, object]], cid_to_doc: Mapping[str, str]
) -> list[str]:
    """Map ranked hits without turning a provenance list into ranked passages.

    Direct passage IDs take precedence. A projection can identify a passage
    only when all its mapped provenance identifies that one document.
    Multi-source facts do not establish an ordering of their source passages.
    """

    retrieved: list[str] = []
    seen: set[str] = set()
    for hit in hits:
        metadata = hit.get("metadata")
        source_cids = (
            metadata.get("source_evidence_cids", [])
            if isinstance(metadata, Mapping)
            else []
        )
        provenance = hit.get("provenance", [])
        direct = cid_to_doc.get(hit.get("id")) if isinstance(hit.get("id"), str) else None
        if direct is not None:
            if direct not in seen:
                seen.add(direct)
                retrieved.append(direct)
            continue
        candidates = [
            *(provenance if isinstance(provenance, list | tuple) else []),
            *(source_cids if isinstance(source_cids, list | tuple) else []),
        ]
        mapped = {cid_to_doc[cid] for cid in candidates if isinstance(cid, str) and cid in cid_to_doc}
        if len(mapped) == 1:
            doc_id = next(iter(mapped))
            if doc_id not in seen:
                seen.add(doc_id)
                retrieved.append(doc_id)
    return retrieved


def recall_at_k(retrieved_ids: Sequence[str], relevant_ids: Iterable[str], k: int) -> float:
    """Fraction of relevant items present in the top-k retrieved list.

    Defined as |relevant ∩ top_k| / |relevant|. Returns 0.0 when there are no
    relevant items (an unanswerable / abstain case contributes 0 recall mass and
    is handled separately by abstention metrics).
    """
    relevant = set(relevant_ids)
    if not relevant:
        return 0.0
    top = list(retrieved_ids)[:k]
    hit = sum(1 for rid in relevant if rid in top)
    return hit / len(relevant)


def dcg_at_k(retrieved_ids: Sequence[str], relevant_ids: Iterable[str], k: int) -> float:
    relevant = set(relevant_ids)
    dcg = 0.0
    for rank, rid in enumerate(list(retrieved_ids)[:k], start=1):
        if rid in relevant:
            dcg += 1.0 / math.log2(rank + 1)
            relevant.remove(rid)
    return dcg


def ndcg_at_k(retrieved_ids: Sequence[str], relevant_ids: Iterable[str], k: int) -> float:
    """Normalized DCG@k with binary relevance."""
    relevant = set(relevant_ids)
    if not relevant:
        return 0.0
    ideal = dcg_at_k(list(relevant), relevant, k)
    if ideal == 0.0:
        return 0.0
    return dcg_at_k(retrieved_ids, relevant, k) / ideal


def precision_at_returned(retrieved_ids: Sequence[str], relevant_ids: Iterable[str]) -> float:
    """Share of what was actually returned that is relevant.

    Same definition as ``mnemosyne.benchmarks`` context precision, but the
    denominator is every returned item rather than a fixed k, so returning a
    full page of noise is penalised. Nothing returned scores 0.0.
    """
    relevant = set(relevant_ids)
    returned = list(retrieved_ids)
    if not returned:
        return 0.0
    return sum(1 for rid in returned if rid in relevant) / len(returned)


def irrelevant_token_ratio(texts: Sequence[str], relevant: Sequence[bool]) -> float:
    """Share of delivered whitespace tokens that belong to irrelevant items."""
    total = irrelevant = 0
    for text, is_relevant in zip(texts, relevant, strict=True):
        count = len(text.split())
        total += count
        if not is_relevant:
            irrelevant += count
    return irrelevant / total if total else 0.0


# --------------------------------------------------------------------------- #
# Latency
# --------------------------------------------------------------------------- #
def percentile(values: Sequence[float], q: float) -> float:
    """Linear-interpolation percentile (q in [0,1]). Matches numpy's default."""
    if not values:
        return float("nan")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = q * (len(ordered) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return ordered[int(pos)]
    frac = pos - lo
    return ordered[lo] * (1 - frac) + ordered[hi] * frac


@dataclass(slots=True)
class LatencySummary:
    count: int
    p50: float
    p95: float
    p99: float
    mean: float
    maximum: float


def latency_summary(values: Sequence[float]) -> LatencySummary:
    if not values:
        return LatencySummary(0, float("nan"), float("nan"), float("nan"), float("nan"), float("nan"))
    return LatencySummary(
        count=len(values),
        p50=percentile(values, 0.50),
        p95=percentile(values, 0.95),
        p99=percentile(values, 0.99),
        mean=sum(values) / len(values),
        maximum=max(values),
    )


# --------------------------------------------------------------------------- #
# Calibration (ECE)
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class ECEResult:
    ece: float
    bins: list[dict]
    n: int


def expected_calibration_error(
    confidences: Sequence[float],
    correct: Sequence[bool],
    n_bins: int = 10,
) -> ECEResult:
    """Standard binned ECE (Naeini et al.).

    ECE = Σ_b (n_b / N) · |acc(b) − conf(b)|, over ``n_bins`` equal-width bins of
    the [0,1] confidence axis. Blueprint §16 target: ECE ≤ 0.05.
    """
    assert len(confidences) == len(correct), "confidence/correct length mismatch"
    n = len(confidences)
    if n == 0:
        return ECEResult(float("nan"), [], 0)
    bins: list[dict] = []
    ece = 0.0
    for b in range(n_bins):
        lo = b / n_bins
        hi = (b + 1) / n_bins
        # Last bin is closed on the right so confidence==1.0 lands somewhere.
        in_bin = [
            i
            for i, c in enumerate(confidences)
            if (c > lo or (b == 0 and c >= lo)) and (c <= hi if b == n_bins - 1 else c <= hi)
        ]
        if not in_bin:
            bins.append({"lo": lo, "hi": hi, "count": 0, "accuracy": None, "confidence": None, "gap": None})
            continue
        acc = sum(1 for i in in_bin if correct[i]) / len(in_bin)
        conf = sum(confidences[i] for i in in_bin) / len(in_bin)
        gap = abs(acc - conf)
        ece += (len(in_bin) / n) * gap
        bins.append(
            {"lo": lo, "hi": hi, "count": len(in_bin), "accuracy": acc, "confidence": conf, "gap": gap}
        )
    return ECEResult(ece=ece, bins=bins, n=n)


def discrimination_auroc(confidences: Sequence[float], labels: Sequence[bool]) -> float:
    """Rank AUROC of ``confidences`` for ``labels`` (ties count 0.5; NaN if one class is empty).

    ECE alone is passed by any constant near the base rate; AUROC shows whether
    confidence separates positives from negatives at all (0.5 = no signal).
    """
    assert len(confidences) == len(labels), "confidence/label length mismatch"
    pos = [c for c, y in zip(confidences, labels) if y]
    neg = [c for c, y in zip(confidences, labels) if not y]
    if not pos or not neg:
        return float("nan")
    wins = sum(1.0 if p > q else 0.5 if p == q else 0.0 for p in pos for q in neg)
    return wins / (len(pos) * len(neg))


def brier_skill_score(confidences: Sequence[float], labels: Sequence[bool]) -> float:
    """Brier skill against the base-rate constant: > 0 only if confidence beats that constant.

    NaN when the labels have a single class (the constant is then perfect).
    """
    assert len(confidences) == len(labels), "confidence/label length mismatch"
    n = len(labels)
    if n == 0:
        return float("nan")
    base = sum(1 for y in labels if y) / n
    reference = base * (1.0 - base)
    if reference == 0.0:
        return float("nan")
    brier = sum((c - (1.0 if y else 0.0)) ** 2 for c, y in zip(confidences, labels)) / n
    return 1.0 - brier / reference


def bootstrap_auroc_interval(
    confidences: Sequence[float],
    labels: Sequence[bool],
    *,
    iterations: int = 2000,
    alpha: float = 0.05,
    seed: int = 1234,
) -> Interval:
    """Percentile-bootstrap CI for :func:`discrimination_auroc` (deterministic seed)."""
    pairs = list(zip(confidences, labels))
    point = discrimination_auroc(confidences, labels)
    if math.isnan(point):
        return Interval(point, point, point, "bootstrap")
    rng = random.Random(seed)
    n = len(pairs)
    stats: list[float] = []
    for _ in range(iterations):
        sample = [pairs[rng.randrange(n)] for _ in range(n)]
        value = discrimination_auroc([c for c, _ in sample], [y for _, y in sample])
        if not math.isnan(value):
            stats.append(value)
    if not stats:
        return Interval(point, point, point, "bootstrap")
    stats.sort()
    return Interval(point, percentile(stats, alpha / 2), percentile(stats, 1 - alpha / 2), "bootstrap")


# --------------------------------------------------------------------------- #
# Confidence intervals
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class Interval:
    point: float
    low: float
    high: float
    method: str

    def as_dict(self) -> dict:
        return {
            "point": _round(self.point),
            "ci_low": _round(self.low),
            "ci_high": _round(self.high),
            "ci_method": self.method,
        }


def wilson_interval(successes: int, total: int, z: float = 1.96) -> Interval:
    """Wilson score interval for a binomial proportion (95% by default).

    Far better than the normal approximation at the extremes we care about
    (block-rate near 1.0, recall near 1.0 or 0.0) and never escapes [0,1].
    """
    if total == 0:
        return Interval(float("nan"), float("nan"), float("nan"), "wilson")
    p = successes / total
    low, high = wilson_bounds(successes, total, z)
    return Interval(point=p, low=low, high=high, method="wilson")


def bootstrap_mean_interval(
    values: Sequence[float],
    *,
    iterations: int = 2000,
    alpha: float = 0.05,
    seed: int = 1234,
) -> Interval:
    """Percentile-bootstrap CI for the mean of ``values`` (deterministic seed).

    Deterministic seeding keeps the harness reproducible — a hard requirement
    for a regression suite (blueprint §33 "continuous regression on every
    change"): the same inputs must yield the same intervals.
    """
    values = list(values)
    if not values:
        return Interval(float("nan"), float("nan"), float("nan"), "bootstrap")
    if len(values) == 1:
        return Interval(values[0], values[0], values[0], "bootstrap")
    rng = random.Random(seed)
    n = len(values)
    means: list[float] = []
    for _ in range(iterations):
        sample = [values[rng.randrange(n)] for _ in range(n)]
        means.append(sum(sample) / n)
    means.sort()
    lo = percentile(means, alpha / 2)
    hi = percentile(means, 1 - alpha / 2)
    return Interval(point=sum(values) / n, low=lo, high=hi, method="bootstrap")


def bootstrap_percentile_interval(
    values: Sequence[float],
    q: float,
    *,
    iterations: int = 2000,
    alpha: float = 0.05,
    seed: int = 4321,
) -> Interval:
    """Percentile-bootstrap CI for a *percentile* statistic (e.g. P95 latency)."""
    values = list(values)
    if not values:
        return Interval(float("nan"), float("nan"), float("nan"), "bootstrap-pctl")
    if len(values) == 1:
        return Interval(values[0], values[0], values[0], "bootstrap-pctl")
    rng = random.Random(seed)
    n = len(values)
    stats: list[float] = []
    for _ in range(iterations):
        sample = [values[rng.randrange(n)] for _ in range(n)]
        stats.append(percentile(sample, q))
    stats.sort()
    return Interval(
        point=percentile(values, q),
        low=percentile(stats, alpha / 2),
        high=percentile(stats, 1 - alpha / 2),
        method="bootstrap-pctl",
    )


def _round(x: float, places: int = 4) -> float:
    if isinstance(x, float) and (math.isnan(x) or math.isinf(x)):
        return x
    return round(x, places)
