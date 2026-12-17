"""Source-only local search keeps scoped BM25 relevance without changing other routes."""

from dataclasses import replace
from datetime import datetime

import pytest

from mnemosyne import pipeline
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Assertion, Evidence, Hit
from mnemosyne.policy import OperatingPolicy
from mnemosyne.retrieval import HashingEmbeddingProvider, LocalSimilarityReranker
from mnemosyne.sqlite_engine import SqliteEngine


AT = "2026-10-22T12:00:00Z"


def append(engine, text, *, tenant="t", **kwargs):
    return engine.append_evidence(Evidence(
        tenant_id=tenant, user_id="u", actor="user", source_type="document",
        content=text, trust_tier=0, access_policy=kwargs.pop("access_policy", {"tenant": tenant}),
        **kwargs,
    ))


@pytest.fixture(params=["local", "sqlite"])
def engine(request, tmp_path):
    policy = OperatingPolicy(top_k=3)
    value = (SqliteEngine(tmp_path / "db", policy=policy) if request.param == "sqlite"
             else LocalMemoryEngine(policy=policy))
    yield value
    if request.param == "sqlite":
        value.close()


def retrieve(engine, query="quasar observatory", **kwargs):
    filt = {"evaluated_at": AT, **kwargs.pop("filt", {})}
    return engine.retrieve(query, tenant_id="t", filt=filt, record_access=False, **kwargs)


def simulate_narrow_channel_cutoff(engine, monkeypatch, excluded):
    """Make the narrow scan miss these sources independently of its scoring kernel."""
    for name in ("lexical_search", "vector_search"):
        channel = getattr(engine, name)

        def limited(query, k, filt, channel=channel):
            hits = channel(query, k, filt)
            if filt.get("query_mode") == "passages":
                return hits
            return [hit for hit in hits if hit.id not in excluded]

        monkeypatch.setattr(engine, name, limited)


def test_default_recovers_long_rare_term_sources_beyond_channel_cutoff(engine, monkeypatch):
    relevant = {
        append(engine, "The quasar observatory is in Cedar Valley. "
               + "Astronomy field notes discuss weather and equipment. " * 20),
        append(engine, "A quasar observatory visit is scheduled. "
               + "Visitors should wear sturdy boots. " * 20),
    }
    for number in range(120):
        append(engine, f"Where is the meeting? The meeting is in room {number}.")
    query = "Where is the quasar observatory?"
    simulate_narrow_channel_cutoff(engine, monkeypatch, relevant)
    old_candidates = engine.lexical_search(query, engine.policy.rerank_width, {"tenant_id": "t"})
    assert relevant.isdisjoint(hit.id for hit in old_candidates)

    widths = []
    lexical_search = engine.lexical_search

    def record_width(query, k, filt):
        if filt.get("query_mode") == "passages":
            widths.append(k)
        return lexical_search(query, k, filt)

    monkeypatch.setattr(engine, "lexical_search", record_width)
    result = retrieve(engine, query)
    assert {hit.id for hit in result.hits[:2]} == relevant
    # The meeting rows share only function words ("where is the"), so the passage
    # relevance floor drops them instead of padding the result to top_k.
    assert len(result.hits) == 2
    assert widths == [100]
    assert result.explain["source_only_local_fallback"] == {
        "applied": True, "ranker": "scoped_bm25", "score_scale": "bm25",
        "candidate_width": 100, "candidate_count": 2,
    }
    assert "query_mode" not in result.explain
    assert result.explain["activation"]["applied"] is False
    scores = [hit.score for hit in result.hits]
    assert scores == sorted(scores, reverse=True)
    assert scores[0] > 1  # BM25 is deliberately not called a probability or cosine.
    assert all(hit.metadata["score_scale"] == "bm25" for hit in result.hits)
    threshold = result.explain["confidence"]["threshold"]
    assert result.explain["confidence"]["prediction_set_size"] == sum(
        score >= max(scores) * threshold for score in scores
    )
    assert 0 <= result.confidence <= 1


def test_default_bm25_reauthorizes_index_and_erasure(engine):
    public = append(engine, "Quasar observatory public notes")
    secret = append(engine, "Quasar observatory classified coordinates", sensitivity=1,
                    access_policy={"tenant": "t", "allow_principals": ["owner"]})
    append(engine, "Quasar observatory other tenant", tenant="other")
    owner = retrieve(engine, filt={"user_id": "owner", "max_sensitivity": 3})
    assert secret in {hit.id for hit in owner.hits}
    guest = retrieve(engine, filt={"user_id": "guest"})
    assert [hit.id for hit in guest.hits] == [public]
    assert engine._passage_bm25_index.texts == ("Quasar observatory public notes",)
    added = append(engine, "Quasar observatory new public measurements")
    assert {hit.id for hit in retrieve(engine, filt={"user_id": "guest"}).hits} == {public, added}
    engine.forget("t", public)
    assert engine._passage_bm25_index is None
    assert [hit.id for hit in retrieve(engine, filt={"user_id": "guest"}).hits] == [added]
    assert engine._passage_bm25_index.texts == ("Quasar observatory new public measurements",)


def test_default_bm25_indexes_only_redacted_content(engine):
    append(engine, "Quasar observatory; secret: hidden-coordinate",
           access_policy={"tenant": "t", "redact_fields": ["secret"],
                          "min_role_for_raw": "operator"})
    result = retrieve(engine)
    assert len(result.hits) == 1
    assert "hidden-coordinate" not in result.hits[0].text
    assert result.hits[0].metadata["privacy"]["redacted"]
    assert engine._passage_bm25_index.texts == (result.hits[0].text,)
    assert "hidden-coordinate" not in engine._passage_bm25_index.postings


def forbid_passage_scan(monkeypatch, engine):
    def forbidden(*args, **kwargs):
        pytest.fail("source-only fallback must not replace this retrieval route")
    monkeypatch.setattr(engine, "passage_candidates", forbidden)


@pytest.mark.parametrize("hashable", [False, True])
def test_mixed_assertion_route_keeps_existing_reranker(engine, monkeypatch, hashable):
    import weakref

    source = append(engine, "Quasar observatory is in Cedar Valley.")
    assertion = engine.upsert_assertion(Assertion(
        tenant_id="t", user_id="u", subject="Quasar observatory", predicate="is in",
        object="Cedar Valley", status="active", source_evidence_cids=[source],
        access_policy={"tenant": "t"},
    ))
    rank = engine._mmr

    class TenantRanker:
        __hash__ = object.__hash__ if hashable else None

        def __call__(self, query, hits, k, *, filt):
            assert filt["tenant_id"] == "t"
            return rank(query, hits, k, filt=filt)

    forbid_passage_scan(monkeypatch, engine)
    with monkeypatch.context() as temporary:
        temporary.setattr(engine, "_mmr", TenantRanker())
        installed = weakref.ref(engine._mmr)
        result = retrieve(engine)
    assert installed() is None, "Signature inspection must not retain the tenant or its ranker"
    assert assertion in {hit.id for hit in result.hits}
    assert "source_only_local_fallback" not in result.explain
    assert all("rerank" in hit.channel for hit in result.hits)


@pytest.mark.parametrize("route", ["graph", "working", "prospective"])
def test_nonempty_additional_routes_are_not_replaced(engine, monkeypatch, route):
    append(engine, "Quasar observatory notes")
    extra = Hit(id="extra", kind="relation", tenant_id="t", branch="main",
                text="Quasar observatory directions", score=1, channel=route,
                provenance=[], trust_tier=0, sensitivity=0)
    scope = {}
    if route == "graph":
        monkeypatch.setattr(engine, "graph_ppr", lambda *a, **kw: [extra])
    elif route == "working":
        scope = {"working_session_id": "active"}
        monkeypatch.setattr(pipeline, "_working_memory_route", lambda *a, **kw: ([extra], {}))
    else:
        owner = {"user_id": "u", "agent_id": "reader"}
        scope = {**owner, "prospective_owner": owner}
        monkeypatch.setattr(pipeline, "prospective_memory_hits", lambda *a, **kw: [extra])
    forbid_passage_scan(monkeypatch, engine)
    result = retrieve(engine, filt=scope)
    assert "extra" in {hit.id for hit in result.hits}
    assert "source_only_local_fallback" not in result.explain


@pytest.mark.parametrize("provider", ["embedding", "reranker"])
def test_custom_embedder_and_reranker_keep_the_bm25_passage_route(engine, provider):
    append(engine, "Quasar observatory notes")

    class OtherEmbedding(HashingEmbeddingProvider):
        pass

    class OtherReranker(LocalSimilarityReranker):
        pass

    if provider == "embedding":
        engine.adapters = replace(engine.adapters, embedding=OtherEmbedding())
    else:
        engine.adapters = replace(engine.adapters, reranker=OtherReranker())
    assert retrieve(engine).explain["source_only_local_fallback"]["ranker"] == "scoped_bm25"


@pytest.mark.parametrize("provider", ["lexical", "graph"])
def test_custom_provider_routes_are_not_replaced(engine, monkeypatch, provider):
    append(engine, "Quasar observatory notes")

    class EmptyRetriever:
        def search(self, *args, **kwargs):
            return []

    engine.adapters = replace(engine.adapters, **{f"{provider}_retriever": EmptyRetriever()})
    forbid_passage_scan(monkeypatch, engine)
    assert "source_only_local_fallback" not in retrieve(engine).explain


def test_historical_search_keeps_existing_route(engine, monkeypatch):
    append(engine, "Quasar observatory notes")
    forbid_passage_scan(monkeypatch, engine)
    assert "source_only_local_fallback" not in retrieve(engine, filt={"as_of": datetime.fromisoformat(AT)}).explain


def test_empty_search_does_not_build_an_index(engine, monkeypatch):
    forbid_passage_scan(monkeypatch, engine)
    result = retrieve(engine)
    assert result.hits == []
    assert result.abstained


def test_unattested_evidence_hit_does_not_trigger_source_fallback(engine, monkeypatch):
    hit = Hit(id="external-result", kind="evidence", tenant_id="t", branch="main",
              text="Quasar observatory", score=1, channel="dense_hash")
    monkeypatch.setattr(engine, "vector_search", lambda *a, **kw: [hit])
    forbid_passage_scan(monkeypatch, engine)
    result = retrieve(engine)
    assert [selected.id for selected in result.hits] == [hit.id]
    assert "source_only_local_fallback" not in result.explain


def test_multimodal_source_keeps_existing_retrieval(engine, monkeypatch):
    source = append(engine, "Quasar observatory photograph", modality="image")
    forbid_passage_scan(monkeypatch, engine)
    result = retrieve(engine)
    assert source in {hit.id for hit in result.hits}
    assert "source_only_local_fallback" not in result.explain


def test_stored_text_embeddings_keep_existing_retrieval(engine, monkeypatch):
    source = append(engine, "A remote mountain research site.",
                    embedding=engine.adapters.embedding.embed("quasar observatory"))
    forbid_passage_scan(monkeypatch, engine)
    result = retrieve(engine)
    assert source in {hit.id for hit in result.hits}
    assert "source_only_local_fallback" not in result.explain


def test_explicit_confidence_keeps_existing_probability_semantics(engine, monkeypatch):
    append(engine, "Quasar observatory location is Cedar Valley. " + "Research notes. " * 30)
    append(engine, "Quasar observatory opening dates are uncertain. " + "Research notes. " * 30,
           metadata={"confidence": 0.1})
    for number in range(12):
        append(engine, f"Common meeting {number} room notes.")
    forbid_passage_scan(monkeypatch, engine)
    result = retrieve(engine)
    assert len(result.hits) == 2
    assert all("rerank" in hit.channel for hit in result.hits)
    assert result.explain["confidence"]["prediction_set_size"] == 0
    assert result.abstained
    assert "source_only_local_fallback" not in result.explain


def test_explicit_confidence_discovered_beyond_channel_cutoff_keeps_old_route(engine, monkeypatch):
    source = append(engine, "The quasar observatory is in Cedar Valley. "
                    + "Astronomy field notes discuss weather and equipment. " * 20,
                    metadata={"confidence": 0.1})
    for number in range(120):
        append(engine, f"Where is the meeting? The meeting is in room {number}.")
    query = "Where is the quasar observatory?"
    simulate_narrow_channel_cutoff(engine, monkeypatch, {source})
    filt = {"tenant_id": "t", "branch": "main"}
    for channel in [engine.vector_search, engine.lexical_search]:
        assert source not in {hit.id for hit in channel(query, engine.policy.rerank_width, filt)}
    # This source is newly found by BM25. Its explicit confidence must not make
    # uncalibrated BM25 scores on sibling candidates look like probabilities.
    assert source == engine.lexical_search(query, 100, {**filt, "query_mode": "passages"})[0].id
    result = retrieve(engine, query)
    assert source in {hit.id for hit in result.hits}
    assert all("rerank" in hit.channel for hit in result.hits)
    assert "source_only_local_fallback" not in result.explain


def test_parallel_and_sequential_source_ranking_match(engine, monkeypatch):
    append(engine, "Quasar observatory is in Cedar Valley.")
    append(engine, "Quasar observation notes.")
    results = []
    for parallel in ["0", "1"]:
        monkeypatch.setenv("MNEMOSYNE_PARALLEL_CHANNELS", parallel)
        results.append(retrieve(engine).to_dict())
    assert results[0] == results[1]


def test_belief_sharing_only_function_words_does_not_hide_the_rare_word_memory(engine):
    for number in range(60):
        append(engine, f"The name of the file is ready; what is the plan for my day {number}?")
    dog = append(engine, "Rex is my dog, a three year old beagle.")
    company = append(engine, "The name of my company is Lumen.")
    engine.upsert_assertion(Assertion(
        tenant_id="t", subject="the name of my company", predicate="is", object="Lumen",
        source_evidence_cids=[company], confidence=0.9, status="active",
    ))
    result = retrieve(engine, "What is the name of my dog?")
    assert "source_only_local_fallback" not in result.explain
    assert dog in {hit.id for hit in result.hits}


def test_warm_passage_search_reuses_dates_until_the_readable_corpus_changes(engine, monkeypatch):
    from mnemosyne import passages

    old = append(engine, "Cedar orchard journal 2019", created_at=datetime.fromisoformat("2024-01-01T12:00:00Z"))
    new = append(engine, "Cedar orchard journal 2020", created_at=datetime.fromisoformat("2024-02-01T12:00:00Z"))
    parsed = []
    parse_dt = passages.parse_dt

    def parse(value):
        parsed.append(value)
        return parse_dt(value)

    monkeypatch.setattr(passages, "parse_dt", parse)
    filt = {"tenant_id": "t", "user_id": "u", "query_mode": "passages"}
    assert [h.id for h in engine.lexical_search("Cedar orchard", 2, filt)] == [new, old]
    parsed.clear()
    assert [h.id for h in engine.lexical_search("latest orchard journal", 2, filt)] == [new, old]
    assert not parsed
    engine.forget("t", new)
    assert [h.id for h in engine.lexical_search("Cedar orchard", 2, filt)] == [old]
