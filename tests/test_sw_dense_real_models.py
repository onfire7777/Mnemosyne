"""Real (non-hashing) embedders and rerankers are first-class retrieval citizens."""

import math
from dataclasses import replace

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.policy import OperatingPolicy
from mnemosyne.retrieval import LocalSimilarityReranker
from mnemosyne.sqlite_engine import SqliteEngine

AT = "2026-10-22T12:00:00Z"
TOPICS = ("observatory", "meeting", "garden", "invoice")


class TopicEmbedding:
    """A deterministic semantic stand-in: one axis per topic word, never a hashing provider."""

    name = "topic-model"
    model = "topic-v1"
    dims = len(TOPICS) + 1

    def __init__(self, shift: float = 0.0):
        self.shift = shift

    def embed(self, text):
        lowered = text.lower()
        vec = [1.0 if topic in lowered else 0.0 for topic in TOPICS] + [1.0]
        norm = math.sqrt(sum(v * v for v in vec))
        return [v / norm for v in vec]

    def embed_many(self, texts):
        return [self.embed(text) for text in texts]


def append(engine, text, **kwargs):
    return engine.append_evidence(Evidence(
        tenant_id="t", user_id="u", actor="user", source_type="document",
        content=text, trust_tier=0, access_policy={"tenant": "t"}, **kwargs,
    ))


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    policy = OperatingPolicy(top_k=8)
    value = (SqliteEngine(tmp_path / "db", policy=policy) if request.param == "sqlite"
             else LocalMemoryEngine(policy=policy))
    embedding = TopicEmbedding()
    value.adapters = replace(value.adapters, embedding=embedding,
                             reranker=LocalSimilarityReranker(embedding_provider=embedding))
    yield value
    if request.param == "sqlite":
        value.close()


def test_semantic_embedder_fuses_bm25_passages_instead_of_losing_them(engine, monkeypatch):
    gold = append(engine, "The quasar sits in Cedar Valley, far from town.")
    for number in range(6):
        append(engine, f"Observatory meeting {number} notes about the telescope roster.")
    # The narrow channels miss the rare-term source; only the passage BM25 scan reaches it.
    for name in ("lexical_search", "vector_search"):
        channel = getattr(engine, name)

        def limited(query, k, filt, channel=channel):
            hits = channel(query, k, filt)
            return hits if filt.get("query_mode") == "passages" else [h for h in hits if h.id != gold]

        monkeypatch.setattr(engine, name, limited)
    result = engine.retrieve("Where is the quasar observatory?", tenant_id="t",
                             filt={"evaluated_at": AT}, record_access=False)
    assert result.explain["source_only_local_fallback"]["ranker"] == "rrf_dense_bm25"
    assert gold in {hit.id for hit in result.hits}
    # The local term-overlap reranker no longer re-sorts a semantic embedder's fused order.
    assert not any("rerank" in hit.channel for hit in result.hits)
