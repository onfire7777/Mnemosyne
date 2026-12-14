"""Real (non-hashing) embedders and rerankers are first-class retrieval citizens."""

import math
from dataclasses import replace

import pytest

from mnemosyne import text as kernels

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


# --- Dense cutoffs follow each query's own score background, not one model's range ---

def _bg(cosines):
    from mnemosyne.retrieval import dense_background

    return dense_background((f"{pos:04d}", cos) for pos, cos in enumerate(cosines))


@pytest.mark.parametrize("shift", [0.0, 0.3, -0.2])  # a base model, an E5-like and an OpenAI-like range
def test_dense_gates_keep_their_decisions_when_the_model_shifts_cosines(shift):
    from mnemosyne.context_composer import _relevance
    from mnemosyne.models import Hit
    from mnemosyne.retrieval import _has_semantically_verified_hit

    background = _bg([0.10 + shift + 0.002 * pos for pos in range(100)])  # 0.10..0.30 (+shift)
    answer, unrelated = 0.62 + shift, 0.27 + shift  # above the background vs inside it
    for cos, expected in ((answer, True), (unrelated, False)):
        meta = {**background, "dense_score": cos, "rerank_is_neural": False}
        assert (_relevance({"coffee"}, "Morning espresso roast.", meta) > 0) is expected
        hit = Hit(id="h", kind="evidence", tenant_id="t", branch="main", text="x", score=0.01,
                  channel="rrf", metadata=meta)
        assert _has_semantically_verified_hit([hit]) is expected


def test_small_backgrounds_keep_the_legacy_cutoffs():
    from mnemosyne.retrieval import dense_floor

    small = _bg([0.9] * 49)
    assert small["dense_bg_rows"] == 49
    assert dense_floor(small, 0.45) == 0.45 and dense_floor(small, 0.65) == 0.65
    assert dense_floor({}, 0.65) == 0.65
    assert dense_floor(_bg([0.9] * 50), 0.45) == pytest.approx(1.0)


def test_layer_floor_uses_its_own_candidates_only_past_twenty():
    from mnemosyne.answering import _layer_dense_floor

    def scores(cosines):
        return [(0, 0.0, cos, 0.0) for cos in cosines]

    wide = [0.70 + 0.001 * pos for pos in range(25)]
    assert _layer_dense_floor([[1.0]] * 25, scores(wide), [1.0]) > 0.75
    assert _layer_dense_floor([[1.0]] * 19, scores(wide[:19]), [1.0]) == 0.45
    assert _layer_dense_floor([[1.0]] * 25, scores(wide), None) == 0.45  # hashing: no query vector


def test_engines_stamp_the_same_dense_background(tmp_path):
    engines = [LocalMemoryEngine(), SqliteEngine(tmp_path / "bg")]
    stamps = []
    for engine in engines:
        embedding = TopicEmbedding()
        engine.adapters = replace(engine.adapters, embedding=embedding,
                                  reranker=LocalSimilarityReranker(embedding_provider=embedding))
        for number in range(60):
            topic = TOPICS[number % len(TOPICS)]
            append(engine, f"Note {number} about the {topic} and other things.")
        hits = engine.vector_search("observatory", 5, {"tenant_id": "t", "branch": "main"})
        assert hits and all(hit.metadata["dense_bg_rows"] == 60 for hit in hits)
        stamps.append({key: hits[0].metadata[key] for key in ("dense_bg_p95", "dense_bg_median")})
        fused = engine.retrieve("observatory", tenant_id="t", filt={"evaluated_at": AT}, record_access=False)
        assert any(hit.metadata.get("dense_bg_rows") == 60 for hit in fused.hits if "dense_score" in hit.metadata)
    assert stamps[0] == pytest.approx(stamps[1])
    engines[1].close()


def test_hashing_default_stamps_no_background():
    engine = LocalMemoryEngine()
    for number in range(60):
        append(engine, f"Observatory note {number}.")
    hits = engine.vector_search("observatory", 5, {"tenant_id": "t", "branch": "main"})
    assert hits and not any("dense_bg_p95" in hit.metadata for hit in hits)


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_subclassed_hashing_stamps_no_background(backend, tmp_path):
    # PostgreSQL skips every hashing provider; Local and SQLite must not loosen gates for a subclass.
    from mnemosyne.retrieval import HashingEmbeddingProvider

    class OtherHashing(HashingEmbeddingProvider):
        pass

    engine = SqliteEngine(tmp_path / "db") if backend == "sqlite" else LocalMemoryEngine()
    engine.adapters = replace(engine.adapters, embedding=OtherHashing())
    for number in range(60):
        append(engine, f"Observatory note {number}.")
    hits = engine.vector_search("observatory", 5, {"tenant_id": "t", "branch": "main"})
    assert hits and not any("dense_bg_p95" in hit.metadata for hit in hits)
    if backend == "sqlite":
        engine.close()


class WideTopicEmbedding(TopicEmbedding):
    """The topic model padded to the 1024 dims PostgreSQL evidence vectors use."""

    name = "topic-model-wide"
    dims = 1024

    def embed(self, text):
        return super().embed(text) + [0.0] * (self.dims - TopicEmbedding.dims)


def test_postgres_dense_background_matches_local_and_sqlite(tmp_path):
    import os
    from uuid import uuid4

    from mnemosyne.postgres_engine import PostgresEngine

    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("disposable PostgreSQL DSN not configured")
    tenant = f"bg-{uuid4().hex}"
    engines = [LocalMemoryEngine(), SqliteEngine(tmp_path / "bg"), PostgresEngine(dsn)]
    stamps = []
    try:
        for engine in engines:
            embedding = WideTopicEmbedding()
            engine.adapters = replace(engine.adapters, embedding=embedding,
                                      reranker=LocalSimilarityReranker(embedding_provider=embedding))
            for number in range(60):
                text = f"Note {number} about the {TOPICS[number % len(TOPICS)]} and other things."
                cid = engine.append_evidence(Evidence(
                    tenant_id=tenant, user_id="u", actor="user", source_type="document",
                    content=text, trust_tier=0, access_policy={"tenant": tenant}))
                assert engine.set_evidence_embedding(tenant, cid, embedding.embed(text))
            hits = engine.vector_search("observatory", 5, {"tenant_id": tenant, "branch": "main"})
            evidence = [hit for hit in hits if hit.kind == "evidence"]
            assert evidence and evidence[0].metadata["dense_bg_rows"] == 60
            stamps.append([evidence[0].metadata[key] for key in ("dense_bg_p95", "dense_bg_median")])
    finally:
        engines[1].close()
        engines[2].close_connections()
    assert stamps[0] == pytest.approx(stamps[1], abs=1e-6)
    assert stamps[0] == pytest.approx(stamps[2], abs=1e-4)


# --- Stored vectors carry their vector space; a same-width model switch heals itself ---

class ReversedTopicEmbedding(TopicEmbedding):
    """Another model of the same width: the same texts land on different axes."""

    name = "topic-model-reversed"

    def embed(self, text):
        return list(reversed(super().embed(text)))


def _use(engine, embedding):
    engine.adapters = replace(engine.adapters, embedding=embedding,
                              reranker=LocalSimilarityReranker(embedding_provider=embedding))


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_same_width_model_switch_rejects_and_reembeds_old_vectors(backend, tmp_path):
    from mnemosyne.retrieval import embedding_space_id
    from mnemosyne.retrieval_maintenance import maintain_retrieval_index

    engine = SqliteEngine(tmp_path / "db") if backend == "sqlite" else LocalMemoryEngine()
    model_a, model_b = TopicEmbedding(), ReversedTopicEmbedding()
    _use(engine, model_a)
    texts = ["The observatory roster.", "The garden plan.", "The invoice total.",
             "The meeting notes.", "A plain remark."]
    cids = [append(engine, text) for text in texts]
    assert maintain_retrieval_index(engine, "t", "u")["indexed"] == 5
    assert {engine.get_evidence("t", cid).metadata["embedding_space"] for cid in cids} == {
        embedding_space_id(model_a)}

    _use(engine, model_b)
    filt = {"tenant_id": "t", "branch": "main"}
    hits = engine.vector_search("The garden plan.", 5, filt)
    assert hits and not any(hit.metadata.get("stored_embedding_used") for hit in hits)
    report = maintain_retrieval_index(engine, "t", "u")
    assert report["indexed"] == 5 and report["pending"] == 0
    assert {engine.get_evidence("t", cid).metadata["embedding_space"] for cid in cids} == {
        embedding_space_id(model_b)}
    hits = engine.vector_search("The garden plan.", 5, filt)
    assert hits[0].id == cids[1] and hits[0].score == pytest.approx(1.0)
    assert hits[0].metadata["stored_embedding_used"] is True
    # Indexed into B: a second pass has nothing left to do.
    assert maintain_retrieval_index(engine, "t", "u")["indexed"] == 0
    if backend == "sqlite":
        engine.close()


@pytest.mark.parametrize("backend", ["local", "sqlite"] + (["sqlite-python"] if kernels.NATIVE else []))
def test_switch_keeps_item_vectors_in_their_own_space(backend, tmp_path, monkeypatch):
    from mnemosyne.models import Assertion

    if backend == "sqlite-python":
        monkeypatch.setattr(kernels, "NATIVE", None)
    engine = LocalMemoryEngine() if backend == "local" else SqliteEngine(tmp_path / "db")
    _use(engine, TopicEmbedding())
    cid = append(engine, "The garden plan is ready.")
    aid = engine.upsert_assertion(Assertion(
        tenant_id="t", user_id="u", subject="garden plan", predicate="is", object="ready",
        source_evidence_cids=[cid], confidence=0.9, status="active"))
    assert engine.set_assertion_embedding("t", aid, TopicEmbedding().embed("garden plan is ready"),
                                          space="topic-model:topic-v1@5")
    # Indexing again into the same space is a no-op; another space replaces the vector.
    assert not engine.set_assertion_embedding("t", aid, [1.0] * 5, only_if_missing=True,
                                              space="topic-model:topic-v1@5")
    targets = engine.list_unembedded_targets("t", space="topic-model-reversed:topic-v1@5")
    assert aid in {row["id"] for row in targets["assertions"]}
    assert not engine.list_unembedded_targets("t", space="topic-model:topic-v1@5")["assertions"]
    try:
        for model, stored in ((TopicEmbedding(), True), (ReversedTopicEmbedding(), False)):
            _use(engine, model)
            hits = engine.vector_search("garden", 5, {"tenant_id": "t", "branch": "main"})
            [fact] = [h for h in hits if h.id == aid]
            assert fact.metadata.get("stored_embedding_used") is stored
    finally:
        engine.close()


class ReversedWideTopicEmbedding(WideTopicEmbedding):
    name = "topic-model-wide-reversed"

    def embed(self, text):
        return list(reversed(super().embed(text)))


def test_postgres_same_width_model_switch_reembeds_old_vectors():
    import os
    from uuid import uuid4

    from mnemosyne.postgres_engine import PostgresEngine
    from mnemosyne.retrieval_maintenance import maintain_retrieval_index

    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("disposable PostgreSQL DSN not configured")
    tenant = f"space-{uuid4().hex}"
    engine = PostgresEngine(dsn)
    try:
        _use(engine, WideTopicEmbedding())
        cids = [engine.append_evidence(Evidence(
            tenant_id=tenant, user_id="u", actor="user", source_type="document", content=text,
            trust_tier=0, access_policy={"tenant": tenant}))
            for text in ("The observatory roster.", "The garden plan.", "The invoice total.")]
        # Capture already embedded all three in the current space. Only the
        # legacy (unstamped) vector should need repair before a model change.
        assert maintain_retrieval_index(engine, tenant, "u")["indexed"] == 0
        assert engine.set_evidence_embedding(tenant, cids[0], WideTopicEmbedding().embed("observatory"))
        assert maintain_retrieval_index(engine, tenant, "u")["indexed"] == 1
        _use(engine, ReversedWideTopicEmbedding())
        filt = {"tenant_id": tenant, "branch": "main"}
        assert not [h for h in engine.vector_search("The garden plan.", 5, filt) if h.kind == "evidence"
                    and h.metadata.get("stored_embedding_used") is not False]
        assert maintain_retrieval_index(engine, tenant, "u")["indexed"] == 3
        top = [h for h in engine.vector_search("The garden plan.", 5, filt) if h.kind == "evidence"][0]
        assert top.id == cids[1] and top.score == pytest.approx(1.0, abs=1e-4)
    finally:
        engine.close_connections()


def test_postgres_branch_copy_keeps_the_assertion_vector_space():
    import os
    from uuid import uuid4

    from mnemosyne.models import Assertion
    from mnemosyne.postgres_engine import PostgresEngine

    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("disposable PostgreSQL DSN not configured")
    tenant = f"space-{uuid4().hex}"
    engine = PostgresEngine(dsn)
    try:
        _use(engine, WideTopicEmbedding())
        cid = engine.append_evidence(Evidence(
            tenant_id=tenant, user_id="u", actor="user", source_type="document",
            content="The garden plan is ready.", trust_tier=0, access_policy={"tenant": tenant}))
        aid = engine.upsert_assertion(Assertion(
            tenant_id=tenant, user_id="u", subject="garden plan", predicate="is", object="ready",
            source_evidence_cids=[cid], confidence=0.9, status="active"))
        assert engine.set_assertion_embedding(tenant, aid, WideTopicEmbedding().embed("garden plan"),
                                              space="another-model@1024")
        engine.branch("fork", tenant_id=tenant)
        # A forked copy of a foreign-space vector must stay foreign, not become a trusted legacy vector.
        targets = engine.list_unembedded_targets(tenant, "fork", space="topic-model-wide@1024")
        assert len(targets["assertions"]) == 1
    finally:
        engine.close_connections()
