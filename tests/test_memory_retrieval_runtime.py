"""Focused checks for useful bounded recall and deferred indexing."""
from dataclasses import replace
import json
import subprocess
from types import SimpleNamespace

import pytest

from mnemosyne.context_composer import compose_context
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.hosts.deadlines import run_bounded
from mnemosyne.hosts.query_embedding import ScopedQueryEmbeddingProvider
from mnemosyne.models import Evidence
from mnemosyne.retrieval import HashingEmbeddingProvider
from mnemosyne.retrieval_maintenance import maintain_retrieval_index
from mnemosyne.sqlite_engine import SqliteEngine


def test_prompt_wrappers_do_not_make_another_project_relevant():
    packet = {"hits": [
        {"id": "game", "kind": "evidence", "text": "Please fully improve all those issues. Make the pixelated game character jump higher."},
        {"id": "memory", "kind": "assertion", "text": "Mnemosyne requires source-linked feedback to learn from recalled memories."},
    ]}
    result = compose_context("What are the biggest remaining issues with Mnemosyne memory and learning?", packet, 5000)
    assert [row["id"] for row in result["packet"]["hits"]] == ["memory"]
    assert result["omitted"] == 1


def test_word_forms_do_not_drop_a_retrieved_memory():
    packet = {"hits": [{"id": "a", "kind": "assertion", "text": "User has a dog named Rex"}]}
    result = compose_context("What are my dogs called?", packet, 4000)
    assert [row["id"] for row in result["packet"]["hits"]] == ["a"]


def test_semantic_reranking_survives_without_literal_overlap_and_rejects_noise():
    packet = {"hits": [
        {"id": "semantic", "text": "The host runs Debian.", "metadata": {"reranker": "http-reranker", "rerank_score": 3, "rerank_score_kind": "logit"}},
        {"id": "noise", "text": "operating system operating system", "metadata": {"reranker": "http-reranker", "rerank_score": -8, "rerank_score_kind": "logit"}},
        {"id": "probability_noise", "text": "cake", "metadata": {"reranker": "http-reranker", "rerank_score": 0.0001}},
    ]}
    result = compose_context("Which operating system?", packet, 5000)
    assert [row["id"] for row in result["packet"]["hits"]] == ["semantic"]


def test_large_irrelevant_set_still_fits_total_delivery_budget():
    packet = {"hits": [{"id": str(i), "text": "chocolate cake"} for i in range(1000)] +
              [{"id": "atlas", "text": "Atlas"}]}
    for budget in (132, 200, 300):
        result = compose_context("Atlas", packet, budget)
        assert result["used_tokens_upper_bound"] <= budget


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_read_never_embeds_missing_documents_and_maintenance_repairs_them(tmp_path, backend):
    engine = LocalMemoryEngine() if backend == "local" else SqliteEngine(tmp_path / "db")
    cid = engine.append_evidence(Evidence("t", "u", "user", "chat", "Atlas runs Debian.", trust_tier=1))
    # Explicitly remove the append-time vector to simulate recovered old rows.
    if backend == "local":
        engine.evidence[engine._evidence_key("t", "main", cid)].embedding = None
    else:
        conn = engine._connect("t")
        with conn:
            conn.execute("UPDATE evidence SET embedding=NULL WHERE cid=?", (cid,))
    calls = []
    hashing = HashingEmbeddingProvider()
    class Provider:
        dims = hashing.dims
        def embed(self, text):
            calls.append(text)
            return hashing.embed(text)
    engine.adapters = replace(engine.adapters, embedding=Provider(), embed_missing_on_read=False)
    filt = {"tenant_id": "t", "user_id": "u", "role": "reader"}
    assert engine.vector_search("Atlas", 5, filt) == []
    assert calls == ["Atlas"]
    report = maintain_retrieval_index(engine, "t", "u")
    assert report["indexed"] == 1 and not report["errors"]
    assert calls[-1] == "Atlas runs Debian."
    assert any(hit.id == cid for hit in engine.vector_search("Atlas", 5, filt))
    engine.close()


def test_maintenance_does_not_embed_other_owner_expired_or_forbidden_sources():
    engine = LocalMemoryEngine()
    for user, policy, metadata in [
        ("other", {}, {}), ("u", {"embed_ok": False}, {}),
        ("u", {}, {"expires_at": "2000-01-01T00:00:00Z"}),
    ]:
        engine.append_evidence(Evidence("t", user, "user", "chat", "Private project fact.",
            trust_tier=1, access_policy=policy, metadata=metadata))
    for source in engine.evidence.values():
        source.embedding = None
    engine.adapters = replace(engine.adapters, embedding=SimpleNamespace(embed=lambda text: pytest.fail("forbidden embedding")))
    assert maintain_retrieval_index(engine, "t", "u")["indexed"] == 0
    engine.close()


def test_provider_timeout_and_local_delivery_have_distinct_observable_outcomes(monkeypatch):
    attempts = []
    def run(command, **kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return SimpleNamespace(stdout=json.dumps({"hits": []}))
    monkeypatch.setattr(subprocess, "run", run)
    response, report = run_bounded(["host"], {"query": "private text"})
    assert response == {"hits": []}
    assert report["degraded"]
    assert [row["status"] for row in report["attempts"]] == ["timeout", "returned"]
    assert "private text" not in json.dumps(report)
    assert attempts[1]["env"]["MNEMOSYNE_LOCAL_RECALL"] == "1"


def test_wiki_and_retrieval_share_only_the_request_owned_query_vector():
    calls = []
    provider = SimpleNamespace(query_prefix="query: ", embed=lambda text: pytest.fail("shared cache"),
                               embed_sensitive=lambda text: calls.append(text) or [1., 0.])
    scoped = ScopedQueryEmbeddingProvider(provider)
    assert scoped.embed_query_sensitive("current project") == scoped.embed_query("current project")
    assert calls == ["query: current project"]
    scoped.embed_sensitive("Private page contents")
    scoped.embed_sensitive("Private page contents")
    assert calls.count("Private page contents") == 2
    ScopedQueryEmbeddingProvider(provider).embed_query("current project")
    assert calls.count("query: current project") == 2


def test_neural_provenance_and_dense_score_rescue_without_spoofed_http_reranker():
    import math

    from mnemosyne.context_composer import _relevance
    from mnemosyne.experience.runtime import _is_high_confidence_hit
    from mnemosyne.models import Hit
    from mnemosyne.retrieval import LocalSimilarityReranker, RetrievalAdapters, _has_semantically_verified_hit

    # Local cross-encoder & ONNX rerankers with rerank_is_neural=True are preserved
    ce_meta = {
        "reranker": "local-cross-encoder:bge-reranker",
        "rerank_is_neural": True,
        "rerank_score_kind": "logit",
        "rerank_raw_score": 3.5,
        "rerank_score": 0.97,
    }
    onnx_meta = {
        "reranker": "onnx-reranker",
        "rerank_is_neural": True,
        "rerank_score_kind": "similarity",
        "rerank_score": 0.85,
    }
    assert _relevance({"coffee"}, "Morning espresso roast.", ce_meta) > 0.6
    assert _relevance({"coffee"}, "Morning espresso roast.", onnx_meta) >= 0.85
    assert _is_high_confidence_hit({"metadata": ce_meta}) is True
    assert _is_high_confidence_hit({"metadata": onnx_meta}) is True

    # Neural rejection is never overridden by dense_score
    rejected_with_dense = {
        "reranker": "local-cross-encoder:bge-reranker",
        "rerank_is_neural": True,
        "rerank_score_kind": "logit",
        "rerank_raw_score": -3.0,
        "dense_score": 0.90,
    }
    assert _relevance({"coffee"}, "Morning espresso roast.", rejected_with_dense) == 0.0

    # Non-neural dense_score >= 0.45 rescues 0-overlap hits; < 0.45 or bad types fail closed
    assert _relevance({"coffee"}, "Morning espresso roast.", {"dense_score": 0.48, "rerank_is_neural": False}) == pytest.approx(0.48)
    assert _relevance({"coffee"}, "Morning espresso roast.", {"dense_score": 0.20, "rerank_is_neural": False}) == 0.0
    for bad in (True, False, float("nan"), float("inf"), "0.9"):
        assert _relevance({"coffee"}, "Morning espresso roast.", {"dense_score": bad}) == 0.0
        assert _is_high_confidence_hit({"metadata": {"rerank_is_neural": True, "rerank_score_kind": "logit", "rerank_raw_score": bad}}) is False

    assert _has_semantically_verified_hit([Hit(id="h1", kind="evidence", tenant_id="t", branch="main", text="x", score=0.01, channel="rrf", metadata={"dense_score": 0.72})]) is True
    assert _has_semantically_verified_hit([Hit(id="h2", kind="evidence", tenant_id="t", branch="main", text="x", score=0.5, channel="rerank", metadata=ce_meta)]) is True

    # Pipeline preserves dense_score across RRF and triggers query_support semantic rescue
    class ParaphraseEmbedder:
        name = "paraphrase-stub"
        dims = 4

        def embed(self, text: str) -> list[float]:
            low = text.lower()
            if "coffee" in low or "espresso" in low:
                return [1.0, 0.0, 0.0, 0.0]
            return [0.0, 1.0, 0.0, 0.0]

    paraphrase = ParaphraseEmbedder()
    eng = LocalMemoryEngine(
        adapters=RetrievalAdapters(
            embedding=paraphrase,
            reranker=LocalSimilarityReranker(embedding_provider=paraphrase),
        )
    )
    cid = eng.append_evidence(Evidence("t", "u", "user", "chat", "Morning espresso roast is Blue Bottle.", trust_tier=1))
    res = eng.retrieve("What coffee?", tenant_id="t")
    assert res.abstained is False
    target = next(h for h in res.hits if h.id == cid)
    assert math.isfinite(target.metadata["dense_score"]) and target.metadata["dense_score"] >= 0.9
    # Source-only semantic search fuses dense with BM25; the local term reranker stays out of it.
    assert target.metadata.get("rerank_is_neural") is not True
    assert res.explain["confidence"]["query_support"]["semantic"]["source"] == "dense_cosine"
    eng.close()


def test_neural_rejection_not_overridden_by_dense_score_and_type_guards():
    from dataclasses import replace as dc_replace
    from types import MappingProxyType

    from mnemosyne.context_composer import _relevance
    from mnemosyne.models import Hit
    from mnemosyne.retrieval import RetrievalAdapters, _has_semantically_verified_hit

    # 1. _has_semantically_verified_hit never falls through to dense_score/hit.score when neural rejected
    rejected_logit_hit = Hit(
        id="h-rej-logit",
        kind="evidence",
        tenant_id="t",
        branch="main",
        text="Background coffee note",
        score=0.95,
        channel="rerank",
        metadata={
            "reranker": "local-cross-encoder:test",
            "rerank_is_neural": True,
            "rerank_score_kind": "logit",
            "rerank_raw_score": -8.0,
            "rerank_score": 0.000335,
            "dense_score": 0.95,
            "stored_embedding_used": True,
            "score_scale": "cosine",
        },
    )
    assert _has_semantically_verified_hit([rejected_logit_hit]) is False

    rejected_sim_hit = Hit(
        id="h-rej-sim",
        kind="evidence",
        tenant_id="t",
        branch="main",
        text="Background coffee note",
        score=0.95,
        channel="rerank",
        metadata={
            "reranker": "onnx-reranker",
            "rerank_is_neural": True,
            "rerank_score_kind": "similarity",
            "rerank_score": 0.15,
            "dense_score": 0.95,
            "stored_embedding_used": True,
        },
    )
    assert _has_semantically_verified_hit([rejected_sim_hit]) is False

    # String neural scores must be rejected fail-closed
    for bad_str in ("0.9", "2.5"):
        assert _has_semantically_verified_hit(
            [
                Hit(
                    id="h-str",
                    kind="evidence",
                    tenant_id="t",
                    branch="main",
                    text="x",
                    score=0.9,
                    channel="rerank",
                    metadata={
                        "rerank_is_neural": True,
                        "rerank_score_kind": "similarity",
                        "rerank_score": bad_str,
                        "dense_score": 0.95,
                    },
                )
            ]
        ) is False

    # 2. _relevance accepts MappingProxyType metadata (neural accept, neural reject, non-neural dense)
    proxy_ce = MappingProxyType(
        {
            "reranker": "local-cross-encoder:test",
            "rerank_is_neural": True,
            "rerank_score_kind": "logit",
            "rerank_raw_score": 3.5,
            "rerank_score": 0.97,
        }
    )
    assert _relevance({"coffee"}, "Morning espresso roast.", proxy_ce) > 0.6
    proxy_rejected = MappingProxyType(
        {
            "rerank_is_neural": True,
            "rerank_score_kind": "logit",
            "rerank_raw_score": -8.0,
            "dense_score": 0.95,
        }
    )
    assert _relevance({"coffee"}, "Morning espresso roast.", proxy_rejected) == 0.0
    proxy_dense = MappingProxyType({"rerank_is_neural": False, "dense_score": 0.62})
    assert _relevance({"coffee"}, "Morning espresso roast.", proxy_dense) == pytest.approx(0.62)

    # 3. Full pipeline: high-cosine embedder + rejecting neural cross-encoder must NOT trigger dense_cosine rescue
    class ParaphraseEmbedder:
        name = "paraphrase-stub"
        dims = 4

        def embed(self, text: str) -> list[float]:
            low = text.lower()
            if "coffee" in low or "espresso" in low:
                return [1.0, 0.0, 0.0, 0.0]
            return [0.0, 1.0, 0.0, 0.0]

    class RejectingNeuralReranker:
        name = "local-cross-encoder:rejector"

        def __init__(self, score_kind: str = "logit", raw_score: float = -8.0, score: float = 0.000335):
            self.score_kind = score_kind
            self.raw_score = raw_score
            self.score = score

        def rerank(self, query: str, hits, k=None):
            out = [
                dc_replace(
                    h,
                    score=self.score,
                    channel="rerank",
                    metadata={
                        **h.metadata,
                        "reranker": self.name,
                        "rerank_is_neural": True,
                        "rerank_score_kind": self.score_kind,
                        "rerank_raw_score": self.raw_score,
                        "rerank_score": self.score,
                    },
                )
                for h in hits
            ]
            return out[:k] if k is not None else out

    for score_kind, raw_score, score in (("logit", -8.0, 0.000335), ("similarity", 0.15, 0.15)):
        eng = LocalMemoryEngine(
            adapters=RetrievalAdapters(
                embedding=ParaphraseEmbedder(),
                reranker=RejectingNeuralReranker(score_kind=score_kind, raw_score=raw_score, score=score),
            )
        )
        eng.append_evidence(Evidence("t", "u", "user", "chat", "Morning espresso roast is Blue Bottle.", trust_tier=0))
        eng.append_evidence(Evidence("t", "u", "user", "chat", "Background gardening note one.", trust_tier=0))
        eng.append_evidence(Evidence("t", "u", "user", "chat", "Background gardening note two.", trust_tier=0))
        res = eng.retrieve("What coffee?", tenant_id="t")
        assert res.abstained is True
        assert "semantic" not in res.explain["confidence"]["query_support"]
        assert res.explain["confidence"]["query_support"]["score"] < 0.5
        eng.close()
