"""Binary relevance metrics. A repeated document consumes a rank but earns no extra credit."""

from collections.abc import Iterable, Sequence
from itertools import islice
from math import log2


def recall_at_k(retrieved_ids: Sequence[str], relevant_ids: Iterable[str], k: int) -> float:
    relevant = set(relevant_ids)
    if not relevant or k <= 0:
        return 0.0
    return len(relevant.intersection(islice(retrieved_ids, k))) / len(relevant)


def precision_at_returned(retrieved_ids: Sequence[str], relevant_ids: Iterable[str]) -> float:
    """Denominator includes every returned result, even when fewer than k were available."""
    return len(set(relevant_ids).intersection(retrieved_ids)) / len(retrieved_ids) if retrieved_ids else 0.0


def dcg_at_k(retrieved_ids: Sequence[str], relevant_ids: Iterable[str], k: int) -> float:
    remaining = set(relevant_ids)
    gain = 0.0
    for rank, doc_id in enumerate(islice(retrieved_ids, max(k, 0)), 1):
        if doc_id in remaining:
            gain += 1.0 / log2(rank + 1)
            remaining.remove(doc_id)
            if not remaining:
                break
    return gain


def ndcg_at_k(retrieved_ids: Sequence[str], relevant_ids: Iterable[str], k: int) -> float:
    relevant = set(relevant_ids)
    if not relevant or k <= 0:
        return 0.0
    ideal = sum(1.0 / log2(rank + 2) for rank in range(min(k, len(relevant))))
    return dcg_at_k(retrieved_ids, relevant, k) / ideal
