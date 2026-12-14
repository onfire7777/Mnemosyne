"""Tests for quantized two-stage vector prefiltering and local adapter discovery."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, HTTPServer

import numpy as np
import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.quantized_vectors import (
    QuantizedVectorIndex,
    auto_local_retrieval_adapters,
    discover_local_embedding_provider,
    discover_local_reranker,
)
from mnemosyne.retrieval import (
    HashingEmbeddingProvider,
    LocalSimilarityReranker,
    RetrievalAdapters,
)
from tests.records import seed_evidence


def test_quantized_index_recall_and_memory_compression():
    rng = np.random.default_rng(42)
    n_docs, dims = 1600, 384
    # Clustered synthetic dense embeddings so nearest neighbors have realistic margins
    centers = rng.standard_normal((32, dims), dtype=np.float32)
    assign = rng.integers(0, 32, size=n_docs)
    docs = centers[assign] + 0.35 * rng.standard_normal((n_docs, dims), dtype=np.float32)
    ids = [f"doc-{i:04d}" for i in range(n_docs)]

    idx = QuantizedVectorIndex.from_vectors(ids, docs)
    mem = idx.memory_bytes()
    assert mem["binary_bytes"] * 30 <= mem["float32_bytes"]
    assert mem["int8_bytes"] * 3 <= mem["float32_bytes"]

    queries = centers[rng.integers(0, 32, size=25)] + 0.25 * rng.standard_normal((25, dims), dtype=np.float32)
    recalls_i8 = []
    recalls_bin = []
    for q in queries:
        exact_top = [doc_id for doc_id, _ in idx.search(q, k=10, mode="exact")]
        i8_top = [doc_id for doc_id, _ in idx.search(q, k=10, mode="int8_rescore")]
        bin_top = [doc_id for doc_id, _ in idx.search(q, k=10, mode="binary_int8_rescore")]
        recalls_i8.append(len(set(exact_top) & set(i8_top)) / 10.0)
        recalls_bin.append(len(set(exact_top) & set(bin_top)) / 10.0)

    assert float(np.mean(recalls_i8)) >= 0.99
    assert float(np.mean(recalls_bin)) >= 0.96


def test_quantized_index_serialization_and_erasure():
    rng = np.random.default_rng(7)
    docs = rng.standard_normal((128, 128), dtype=np.float32)
    ids = [f"cid-{i:03d}" for i in range(128)]
    idx = QuantizedVectorIndex.from_vectors(ids, docs)
    q = docs[17]

    top_before = idx.search(q, k=5, mode="int8_rescore")
    assert top_before[0][0] == "cid-017"

    # Round-trip with float32 and compact int8-only
    restored_full = QuantizedVectorIndex.from_bytes(idx.to_bytes(include_float32=True))
    assert restored_full.search(q, k=5, mode="exact") == idx.search(q, k=5, mode="exact")

    compact_bytes = idx.to_bytes(include_float32=False)
    assert len(compact_bytes) < len(idx.to_bytes(include_float32=True)) // 2
    restored_compact = QuantizedVectorIndex.from_bytes(compact_bytes)
    assert restored_compact.search(q, k=5, mode="int8_rescore")[0][0] == "cid-017"

    # Physical erasure removes target ID completely
    removed = idx.remove_ids(["cid-017", "nonexistent"])
    assert removed == 1
    assert "cid-017" not in idx.ids
    assert idx._native is None  # The old vector buffer must be released before the next query.
    top_after = idx.search(q, k=10, mode="exact")
    assert all(doc_id != "cid-017" for doc_id, _ in top_after)


@pytest.mark.parametrize("limit", ["max_sensitivity", "max_trust_tier", "embed_missing_on_read"])
def test_warm_quantized_results_follow_current_policy(limit):
    class Provider:
        def embed(self, text):
            return [1.0, 0.0] if text == "beacon" else [0.0, 1.0]

    engine = LocalMemoryEngine(adapters=RetrievalAdapters(embedding=Provider()))
    for i in range(66):
        seed_evidence(engine, "t", "u", f"orchard {i}", trust_tier=1)
    cid = seed_evidence(engine, "t", "u", "beacon", trust_tier=2, sensitivity=1,
                        access_policy={"tenant": "t", "embed_ok": True})
    filt = {"tenant_id": "t", "user_id": "u", "quantized_prefilter": True}
    hit, = engine.vector_search("beacon", 3, filt)
    assert hit.id == cid and hit.metadata["quantized_prefilter"] == "auto"
    settings = engine.adapters, engine.policy
    if limit == "embed_missing_on_read":
        engine.adapters = replace(engine.adapters, embed_missing_on_read=False)
    else:
        engine.policy = replace(engine.policy, **{limit: 1 if limit == "max_trust_tier" else 0})
    assert engine.vector_search("beacon", 3, filt) == []
    engine.adapters, engine.policy = settings
    assert engine.vector_search("beacon", 3, filt)[0].id == cid


def test_small_quantized_fallback_embeds_each_candidate_once():
    class Provider:
        def embed(self, text):
            calls.append(text)
            return [1.0, 0.0]

    calls = []
    engine = LocalMemoryEngine(adapters=RetrievalAdapters(embedding=Provider()))
    cid = seed_evidence(engine, "t", "u", "orchard")
    calls.clear()
    hits = engine.vector_search("fruit", 3, {"tenant_id": "t", "user_id": "u", "quantized_prefilter": True})
    assert [h.id for h in hits] == [cid]
    assert calls == ["fruit", "orchard"]


def test_loopback_cross_encoder_discovery_and_logit_sigmoid(monkeypatch):
    class MockRerankHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_GET(self):
            if self.path == "/health":
                body = json.dumps(
                    {"status": "ok", "reranker": {"model": "mock-ce", "backend": "cross-encoder"}}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            # Verify raw query was sent without E5 "query: " prefix
            assert not payload["query"].startswith("query: ")
            docs = payload["documents"]
            # Emit raw CrossEncoder logits including negative values
            results = [
                {"index": i, "score": 4.0 if "gold" in doc else -5.0}
                for i, doc in enumerate(docs)
            ]
            body = json.dumps({"model": "mock-ce", "results": results}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), MockRerankHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("MNEMOSYNE_LOCAL_RERANKER_URL", f"http://127.0.0.1:{port}/rerank")
        monkeypatch.setenv("MNEMOSYNE_LOCAL_EMBEDDING_URL", "http://127.0.0.1:9/v1/embeddings")
        monkeypatch.setenv("MNEMOSYNE_ALLOWED_INTERNAL_HOSTS", "127.0.0.1")
        reranker = discover_local_reranker(probe_timeout_seconds=1.0)
        from mnemosyne.models import Hit

        hits = [
            Hit(id="a", kind="evidence", tenant_id="t", branch="main", text="distractor", score=0.8, channel="dense"),
            Hit(id="b", kind="evidence", tenant_id="t", branch="main", text="gold answer", score=0.4, channel="dense"),
        ]
        ranked = reranker.rerank("find gold", hits, k=2)
        assert [h.id for h in ranked] == ["b", "a"]
        # Sigmoid(4.0) ~ 0.982, Sigmoid(-5.0) ~ 0.0067 -> both strictly inside (0, 1)
        assert 0.95 < ranked[0].score < 1.0
        assert 0.0 < ranked[1].score < 0.05
        assert ranked[0].metadata["rerank_raw_score"] == 4.0
        assert ranked[0].metadata["rerank_is_neural"] is True
        assert ranked[1].metadata["rerank_is_neural"] is True
    finally:
        server.shutdown()
        server.server_close()

    # Offline fallback returns deterministic LocalSimilarityReranker & HashingEmbeddingProvider
    adapters = auto_local_retrieval_adapters(allow_loopback_http=False, allow_inprocess_onnx=False)
    assert isinstance(adapters.embedding, HashingEmbeddingProvider)
    assert isinstance(adapters.reranker, LocalSimilarityReranker)
    assert isinstance(discover_local_embedding_provider(allow_loopback_http=False, allow_inprocess_onnx=False), HashingEmbeddingProvider)


def test_local_similarity_reranker_provenance_and_hashing_wrapper_detection():
    from mnemosyne.hosts.query_embedding import ScopedQueryEmbeddingProvider
    from mnemosyne.models import Hit
    from mnemosyne.retrieval import is_hashing_embedding_provider, is_neural_rerank_metadata

    hashing = HashingEmbeddingProvider(dims=32)
    scoped_hashing = ScopedQueryEmbeddingProvider(hashing)
    assert is_hashing_embedding_provider(hashing) is True
    assert is_hashing_embedding_provider(scoped_hashing) is True
    assert is_hashing_embedding_provider(None) is True

    class SemanticStub:
        name = "semantic-stub"
        dims = 4

        def embed(self, text: str) -> list[float]:
            return [1.0, 0.0, 0.0, 0.0] if "alpha" in text else [0.0, 1.0, 0.0, 0.0]

    semantic = SemanticStub()
    assert is_hashing_embedding_provider(semantic) is False
    assert is_hashing_embedding_provider(ScopedQueryEmbeddingProvider(semantic)) is False

    hit = Hit(id="h1", kind="evidence", tenant_id="t", branch="main", text="alpha note", score=0.4, channel="dense")
    hash_ranked = LocalSimilarityReranker(embedding_provider=hashing).rerank("alpha", [hit], 1)
    assert hash_ranked[0].metadata["rerank_is_neural"] is False
    assert "dense_score" not in hash_ranked[0].metadata
    assert is_neural_rerank_metadata(hash_ranked[0].metadata) is False

    sem_ranked = LocalSimilarityReranker(embedding_provider=semantic).rerank("alpha", [hit], 1)
    assert sem_ranked[0].metadata["rerank_is_neural"] is False
    assert sem_ranked[0].metadata["dense_score"] == pytest.approx(1.0)
    assert is_neural_rerank_metadata(sem_ranked[0].metadata) is False

    # Legacy http-reranker remains neural unless rerank_is_neural=False is explicit
    assert is_neural_rerank_metadata({"reranker": "http-reranker"}) is True
    assert is_neural_rerank_metadata({"reranker": "http-reranker", "rerank_is_neural": False}) is False
    assert is_neural_rerank_metadata({"reranker": "onnx-reranker", "rerank_is_neural": True}) is True
    assert is_neural_rerank_metadata({"reranker": "onnx-reranker", "rerank_is_neural": 1}) is False


def test_engine_quantized_prefilter_custody_parity():
    @dataclass(frozen=True)
    class DenseMockProvider:
        dims: int = 64
        name: str = "dense-mock"

        def embed(self, text: str) -> list[float]:
            return HashingEmbeddingProvider(dims=self.dims).embed(text)

    eng = LocalMemoryEngine(adapters=RetrievalAdapters(embedding=DenseMockProvider()))
    for i in range(80):
        seed_evidence(
            eng, "t1", "u1",
            f"Document {i} about distributed database consensus raft paxos" if i == 42 else f"Filler note {i} gardening",
            source_type="note", access_policy={"tenant": "t1", "allow_principals": ["u1"]},
        )
    # Cross-tenant secret item must never leak through quantized prefilter
    secret_cid = seed_evidence(
        eng, "t2", "u2", "distributed database consensus raft paxos secret",
        source_type="note", access_policy={"tenant": "t2", "allow_principals": ["u2"]},
    )
    hits_q = eng.vector_search(
        "distributed database consensus raft",
        k=5,
        filt={"tenant_id": "t1", "user_id": "u1", "quantized_prefilter": True, "quantized_mode": "int8_rescore"},
    )
    hits_exact = eng.vector_search(
        "distributed database consensus raft",
        k=5,
        filt={"tenant_id": "t1", "user_id": "u1"},
    )
    assert hits_q[0].id == hits_exact[0].id
    assert all(h.id != secret_cid for h in hits_q)
    assert hits_q[0].metadata.get("quantized_prefilter") == "int8_rescore"
