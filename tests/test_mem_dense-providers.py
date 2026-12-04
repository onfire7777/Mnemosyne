from dataclasses import replace

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.retrieval_maintenance import _embedding_windows, maintain_retrieval_index


class _TruncatingProvider:
    """Reads only the first 2000 characters, like a 512-token encoder."""

    name = "fake-truncating"
    dims = 2

    def embed(self, text):
        return [1.0, 0.0] if "zeppelin" in text[:2000] else [0.0, 1.0]

    def embed_many(self, texts):
        return [self.embed(text) for text in texts]


@pytest.mark.parametrize("count", [1, 2])
def test_maintenance_embeds_facts_past_the_encoder_input_limit(count):
    engine = LocalMemoryEngine()
    filler = "ordinary conversation about the weather and lunch plans. " * 120
    long_cids = [
        engine.append_evidence(Evidence("t", "u", "user", "chat", filler + f"The airship {i} was a zeppelin."))
        for i in range(count)
    ]
    short = engine.append_evidence(Evidence("t", "u", "user", "chat", "A short zeppelin note."))
    for cid in [*long_cids, short]:
        engine.evidence[engine._evidence_key("t", "main", cid)].embedding = None
    engine.adapters = replace(engine.adapters, embedding=_TruncatingProvider())

    assert maintain_retrieval_index(engine, "t", "u")["indexed"] == count + 1
    for cid in long_cids:
        vector = engine.get_evidence("t", cid).embedding
        assert vector[0] > 0.0  # the late fact reaches the stored vector
        assert sum(v * v for v in vector) == pytest.approx(1.0)
    assert engine.get_evidence("t", short).embedding == [1.0, 0.0]  # short text unchanged
    engine.close()


def test_embedding_windows_overlap_and_reach_the_end():
    text = "".join(chr(97 + i % 26) for i in range(5000))
    windows = _embedding_windows(text, 2000)
    assert all(len(w) <= 2000 for w in windows)
    assert windows[0] == text[:2000] and text.endswith(windows[-1])
    assert _embedding_windows("short", 2000) == ["short"]
    assert _embedding_windows(text, None) == [text]
    huge = "x" * 2_000_000 + "END"
    capped = _embedding_windows(huge, 2000)
    assert len(capped) <= 32 and capped[0] == huge[:2000] and capped[-1].endswith("END")


def test_wrapped_hashing_provider_is_not_windowed():
    from types import SimpleNamespace

    from mnemosyne.retrieval import HashingEmbeddingProvider
    from mnemosyne.retrieval_maintenance import _embedding_input_chars

    assert _embedding_input_chars(SimpleNamespace(provider=HashingEmbeddingProvider())) is None
    assert _embedding_input_chars(SimpleNamespace(name="neural")) == 2000


def test_http_document_prefix_applies_to_documents_only(monkeypatch):
    from mnemosyne.retrieval import HttpEmbeddingProvider, embed_query

    calls = []

    def _capture(url, payload, api_key, timeout, **_kwargs):
        texts = payload["input"]
        calls.append(texts)
        if isinstance(texts, list):
            return {"data": [{"index": i, "embedding": [1.0, float(i)]} for i in range(len(texts))]}
        return {"embedding": [1.0, 0.0]}

    monkeypatch.setattr("mnemosyne.retrieval._post_json", _capture)
    provider = HttpEmbeddingProvider(url="https://embed.test/a", dims=2, document_prefix="passage: ",
                                     cache_scope="dense-providers-doc-prefix")
    provider.embed("doc")
    provider.embed_sensitive("secret doc")
    provider.embed_many(["d1", "d2"])
    embed_query(provider, "q")
    assert calls == ["passage: doc", "passage: secret doc", ["passage: d1", "passage: d2"], "query: q"]

    # Same text under another document prefix is a different cache entry.
    calls.clear()
    from dataclasses import replace as dc_replace
    dc_replace(provider, document_prefix="").embed("doc")
    assert calls == ["doc"]


def test_env_prefixes_reach_http_provider(monkeypatch):
    from mnemosyne.retrieval import retrieval_adapters_from_env

    monkeypatch.delenv("MNEMOSYNE_EMBEDDING_QUERY_PREFIX", raising=False)
    monkeypatch.delenv("MNEMOSYNE_EMBEDDING_DOCUMENT_PREFIX", raising=False)
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_PROVIDER", "http")
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_URL", "https://embed.test/a")
    unset = retrieval_adapters_from_env().embedding
    assert (unset.query_prefix, unset.document_prefix) == ("query: ", "")
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_QUERY_PREFIX", "")
    monkeypatch.setenv("MNEMOSYNE_EMBEDDING_DOCUMENT_PREFIX", "passage: ")
    embedding = retrieval_adapters_from_env().embedding
    assert (embedding.query_prefix, embedding.document_prefix) == ("", "passage: ")


@pytest.mark.parametrize(("meta", "expected"), [
    ({"query_prefix": "Q> "}, "Q> "),
    ({"model": "BAAI/bge-small-en-v1.5"}, "Represent this sentence for searching relevant passages: "),
    ({}, ""),
])
def test_discovered_provider_takes_reported_or_known_query_prefix(monkeypatch, meta, expected):
    from mnemosyne import quantized_vectors

    health = {"status": "ok", "embedding": {"model": "fixture", "dimensions": 3,
                                            "backend": "sentence-transformers", **meta}}
    monkeypatch.setattr(quantized_vectors, "_probe_endpoint_health", lambda *_a, **_k: health)
    provider = quantized_vectors.discover_local_embedding_provider(allow_inprocess_onnx=False)
    assert provider.query_prefix == expected


def test_fastembed_provider_embeds_queries_with_query_embed():
    from mnemosyne.quantized_vectors import FastEmbedLocalProvider

    class Model:
        def embed(self, texts):
            return [[1.0, 0.0] for _ in texts]

        def query_embed(self, texts):
            return [[0.0, 2.0] for _ in texts]

    provider = FastEmbedLocalProvider(_model=Model(), dims=2)
    assert provider.embed_query("q") == [0.0, 1.0]
    assert provider.embed("d") == [1.0, 0.0]


@pytest.mark.parametrize("lift", ["pad", "project"])
def test_embedding_service_lift_modes(monkeypatch, lift):
    import importlib.util
    import math
    import random
    import sys
    from pathlib import Path

    monkeypatch.setenv("EMBEDDING_SERVICE_FORCE_FALLBACK", "1")
    monkeypatch.setenv("EMBEDDING_SERVICE_LIFT", lift)
    path = Path(__file__).resolve().parents[1] / "services" / "embedding" / "app.py"
    spec = importlib.util.spec_from_file_location("_dense_providers_embedding_app", path)
    app = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, app)
    spec.loader.exec_module(app)
    backend = app.Backend()
    assert backend.info()["embedding"]["lift"] == lift
    rng = random.Random(7)
    vecs = [[rng.gauss(0, 1) for _ in range(384)] for _ in range(4)]
    lifted = [backend._project(v) for v in vecs]
    assert all(len(v) == 1024 for v in lifted)

    def cos(a, b):
        return sum(x * y for x, y in zip(a, b)) / math.sqrt(sum(x * x for x in a) * sum(y * y for y in b))

    exact = all(abs(cos(vecs[0], v) - cos(lifted[0], w)) < 1e-9 for v, w in zip(vecs[1:], lifted[1:]))
    assert exact is (lift == "pad")


def test_quantized_auto_mode_keeps_recall_on_dense_clusters():
    np = pytest.importorskip("numpy")
    from mnemosyne.quantized_vectors import QuantizedVectorIndex

    rng = np.random.default_rng(3)
    n, centres, noise, dims = 4000, 10, 2.0, 384
    centers = rng.standard_normal((centres, dims), dtype=np.float32)
    docs = centers[rng.integers(0, centres, size=n)] + noise * rng.standard_normal((n, dims), dtype=np.float32)
    idx = QuantizedVectorIndex.from_vectors([f"d{i}" for i in range(n)], docs)
    queries = centers[rng.integers(0, centres, size=30)] + noise * rng.standard_normal((30, dims), dtype=np.float32)
    recalls = []
    for q in queries:
        exact = {i for i, _ in idx.search(q, k=10, mode="exact")}
        auto = {i for i, _ in idx.search(q, k=10, mode="auto")}
        recalls.append(len(exact & auto) / 10)
    assert float(np.mean(recalls)) >= 0.99
