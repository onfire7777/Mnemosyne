"""Opt-in semantic retrieval: stub models only, no downloads and no network."""

from __future__ import annotations


class StubModel:
    """Counts fastembed calls; vectors depend only on the text."""

    def __init__(self, dims: int = 4) -> None:
        self.dims = dims
        self.calls: list[tuple[str, list[str]]] = []

    def _vec(self, text: str, salt: int = 0) -> list[float]:
        return [float((len(text) + i + salt) % 5 + 1) for i in range(self.dims)]

    def embed(self, texts):
        self.calls.append(("embed", list(texts)))
        return [self._vec(text) for text in texts]

    def query_embed(self, texts):
        self.calls.append(("query_embed", list(texts)))
        return [self._vec(text, salt=1) for text in texts]


def test_fastembed_provider_has_query_sensitive_paths_and_bounded_public_cache():
    from mnemosyne.quantized_vectors import FastEmbedLocalProvider

    model = StubModel()
    provider = FastEmbedLocalProvider(_model=model, dims=4, cache_size=2)
    first = provider.embed_many(["a", "bb", "a"])
    assert model.calls == [("embed", ["a", "bb"])]
    assert provider.embed("a") == first[0] and len(model.calls) == 1
    provider.embed("ccc")  # evicts the least recently used entry ("bb")
    provider.embed("bb")
    assert model.calls[-1] == ("embed", ["bb"])

    model.calls.clear()
    provider.embed_sensitive("private note")
    provider.embed_sensitive("private note")
    assert model.calls == [("embed", ["private note"])] * 2
    assert "private note" not in provider._cache
    provider.embed_query("question")
    assert model.calls[-1] == ("query_embed", ["question"])
    assert provider.embed_query_sensitive("q") == provider.embed_query("q")


def test_local_similarity_reranker_embeds_candidates_in_one_batch():
    from mnemosyne.models import Hit
    from mnemosyne.quantized_vectors import FastEmbedLocalProvider
    from mnemosyne.retrieval import LocalSimilarityReranker

    hits = [
        Hit(id=f"e{i}", kind="evidence", tenant_id="t", branch="main", text=text, score=0.1, channel="dense")
        for i, text in enumerate(["I work as a pediatric nurse", "My car is a blue hatchback", "I am allergic to peanuts"])
    ]
    model = StubModel()
    batched = LocalSimilarityReranker(embedding_provider=FastEmbedLocalProvider(_model=model, dims=4))
    ranked = batched.rerank("what is my profession", hits, 3)
    assert [kind for kind, _ in model.calls] == ["query_embed", "embed"]
    assert len(model.calls[1][1]) == 3

    class PerItem:
        name, dims = "per-item", 4

        def __init__(self):
            self.inner = FastEmbedLocalProvider(_model=StubModel(), dims=4)

        def embed(self, text):
            return self.inner.embed(text)

        def embed_query(self, text):
            return self.inner.embed_query(text)

    sequential = LocalSimilarityReranker(embedding_provider=PerItem()).rerank("what is my profession", hits, 3)
    assert [(hit.id, hit.score) for hit in ranked] == [(hit.id, hit.score) for hit in sequential]
