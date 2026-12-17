"""MMR with each hit embedded once and sparse dot products selects exactly what the pure loop does."""

from __future__ import annotations

import random

import pytest

from mnemosyne import text
from mnemosyne.algorithms import mmr_from_vectors, mmr_select, normalized_mmr_context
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


def test_normalized_selection_does_not_resend_the_question(engine, monkeypatch):
    from mnemosyne import _engine_common, postgres_engine

    calls = []

    def record(_provider, query):
        calls.append(query)
        return [0.0, 1.0]

    hits = _hits(random.Random(42))[:2]
    hits[0].score, hits[1].score = 0.9, 0.1
    vectors = [[1.0, 0.0], [0.0, 1.0]]
    monkeypatch.setenv("MNEMOSYNE_PG_MMR_SPACE", "stored")
    for module in (_engine_common, postgres_engine):
        monkeypatch.setattr(module, "embed_query", record)
    monkeypatch.setattr(engine, "_embeddings_for_hits", lambda *args: vectors)
    monkeypatch.setattr(engine, "_stored_hit_vectors", lambda *args: vectors, raising=False)
    with normalized_mmr_context():
        assert engine._mmr("normalized", hits, 2) == hits
    assert calls == []
    engine._mmr("ordinary", hits, 2)
    assert calls == ["ordinary"]


@pytest.mark.parametrize("special", [
    None, [], [float("inf"), 0.0], (0., float("nan")), ("0", 1.), ["bad"], [0.0], (0, 1 << 1800),
])
def test_normalized_mmr_prefers_compatible_vectors_to_text(special):
    hits = _hits(random.Random(42))[:4]
    for hit, score in zip(hits, (10., 8., 7., 6.), strict=True):
        hit.score = score
    hits[2].text = hits[0].text
    vectors = [[1., 0.], [1., 0.], special, [0., 1.]]
    assert mmr_from_vectors(hits, 2, [], vectors, 0.5, normalized=True) == [hits[0], hits[3]]
    vectors[2] = (0., 1.)
    assert mmr_from_vectors(hits, 2, [], vectors, 0.5, normalized=True) == [hits[0], hits[2]]


def test_normalized_mmr_treats_overflowing_scores_like_infinity():
    hits = _hits(random.Random(42))[:3]
    hits[0].score, hits[1].score, hits[2].score = 1 << 1800, float("inf"), 1.
    assert mmr_from_vectors(hits, 1, [], [None] * 3, .7, normalized=True) == [hits[2]]
