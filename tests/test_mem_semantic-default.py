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
