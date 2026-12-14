"""MMR with each hit embedded once and sparse dot products selects exactly what the pure loop does."""

from __future__ import annotations

import random

import pytest

from mnemosyne import text
from mnemosyne.algorithms import mmr_select
from mnemosyne.models import Hit
from mnemosyne.text import hashing_embedding

WORDS = "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi omicron pi rho".split()


def _hits(rng: random.Random) -> list[Hit]:
    hits = []
    for i in range(rng.randint(0, 25)):
        words = rng.sample(WORDS, rng.randint(1, 6))
        hits.append(Hit(id=f"h{i}", kind="assertion", tenant_id="t", branch="main", text=" ".join(words),
                        score=rng.choice([0.0, 0.5, rng.random(), rng.random() * 3]), channel="dense"))
    return hits


@pytest.mark.parametrize("seed", range(150))
def test_mmr_embedding_each_hit_once_selects_like_the_pure_loop(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(text, "NATIVE", None)
    rng = random.Random(seed)
    hits = _hits(rng)
    dims = rng.choice([16, 64, 256])
    missing = {hit.id for hit in hits if rng.random() < 0.15}
    # Some hits carry "stored" dense vectors of another length, as stored embeddings can.
    stored = {hit.id: [rng.uniform(-1, 1) for _ in range(rng.choice([dims, dims // 2]))]
              for hit in hits if rng.random() < 0.2}

    calls = []

    def embed(hit: Hit) -> list[float] | None:
        calls.append(hit.id)
        if hit.id in missing:
            return None
        return list(stored[hit.id]) if hit.id in stored else hashing_embedding(hit.text, dims)

    query_vec = hashing_embedding(" ".join(rng.sample(WORDS, 3)), dims)
    k = rng.randint(0, 12)
    mmr_lambda = rng.choice([0.0, 0.3, 0.5, 0.7, 1.0])
    pure = mmr_select(hits, k, query_vec=query_vec, embed_hit=embed, mmr_lambda=mmr_lambda)
    calls.clear()
    once = mmr_select(hits, k, query_vec=query_vec, embed_hit=embed, mmr_lambda=mmr_lambda, embed_once=True)
    assert [hit.id for hit in once] == [hit.id for hit in pure]
    assert calls == ([hit.id for hit in hits] if k else [])


def test_non_finite_fallback_preserves_selection_without_reembedding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(text, "NATIVE", None)
    hits = [Hit(id=f"h{i}", kind="assertion", tenant_id="t", branch="main", text=f"w{i}", score=0.1 * i, channel="d")
            for i in range(4)]
    vectors = {"h0": [float("nan"), 1.0], "h1": [0.0, 1.0], "h2": [1.0, 0.0], "h3": [0.5, 0.5]}
    calls = []

    def embed(hit):
        calls.append(hit.id)
        return vectors[hit.id]

    pure = mmr_select(hits, 3, query_vec=[1.0, 0.0], embed_hit=embed, mmr_lambda=0.5)
    calls.clear()
    once = mmr_select(hits, 3, query_vec=[1.0, 0.0], embed_hit=embed, mmr_lambda=0.5, embed_once=True)
    assert [hit.id for hit in once] == [hit.id for hit in pure]
    assert calls == list(vectors)


def test_normalized_mmr_uses_all_prior_choices_and_text_when_vectors_missing():
    hits = [
        Hit(id=str(i), tenant_id="t", kind="evidence", branch="main", text=content, score=score, channel="lexical")
        for i, (content, score) in enumerate((
            ("garden basil", 100), ("basil garden", 99), ("city tour", 70), ("new recipe", 60),
        ))
    ]
    vectors = [None, [0., 1.], [1., 0.], [0., 1.]]
    for scale in (1., 0.0001):
        for hit in hits:
            hit.score *= scale
        selected = mmr_select(hits, 3, query_vec=[], embed_hit=lambda h: vectors[int(h.id)],
                              mmr_lambda=0.5, normalized_relevance=True)
        assert [h.id for h in selected] == ["0", "2", "3"]
