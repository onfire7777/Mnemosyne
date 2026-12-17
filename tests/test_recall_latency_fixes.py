"""Regression tests for recall & retrieval latency optimizations and parity invariants."""

from __future__ import annotations

import threading
from dataclasses import dataclass

from mnemosyne.access_policy import may_read_item
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.experience.writer import LearningWriter
from mnemosyne.hosts.query_embedding import ScopedQueryEmbeddingProvider
from mnemosyne.passages import PassageGraph, PassageIndex
from mnemosyne.policy import OperatingPolicy
from mnemosyne.retrieval import _evidence_sources_readable
from mnemosyne.sqlite_engine import SqliteEngine
from mnemosyne.text import (
    _hashing_embedding_pure,
    _lexical_score_pure,
    _tokenize_pure,
    hashing_embedding,
    lexical_scan,
    lexical_score,
    tokenize,
)
from tests.records import sample_hit, seed_assertion, seed_evidence, seed_relation


def test_separator_only_non_ascii_exact_parity():
    cases = [
        "hello — world … “smart quotes” ‘single’ • bullet\u00a0nbsp",
        "path/to/file.py → line 42 – fixed\u200bzero-width",
        "café naïve résumé 日本語 🚀 emoji — mixed",
        "plain ascii 12345_test",
        "— – … • ★ ☆ → ←",
    ]
    queries = [
        "hello world smart quotes",
        "path line fixed",
        "café résumé — mixed",
        "ascii 12345",
    ]
    for text in cases:
        assert tokenize(text) == _tokenize_pure(text)
        assert hashing_embedding(text, 256) == list(_hashing_embedding_pure(text, 256))
    for query in queries:
        expected = [_lexical_score_pure(query, text) for text in cases]
        assert [lexical_score(query, text) for text in cases] == expected
        assert lexical_scan(query, cases) == expected


def test_access_updates_only_changed_snapshots_and_skips_fts(tmp_path, monkeypatch):
    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "1")
    filt = {"tenant_id": "t1"}
    with SqliteEngine(tmp_path / "store") as eng:
        cid = seed_evidence(
            eng, "t1", "u1", "quantum memory latency optimization benchmark",
            source_type="note",
        )
        aid = seed_assertion(eng, "t1", "user", "likes", "oranges", status="active", user_id="u1")
        before = eng._scan_oracle(filt)
        key = before._evidence_key("t1", "main", cid)
        conn = eng._connect("t1")
        changes_before = conn.total_changes
        hit = sample_hit(
            cid, "quantum memory latency optimization benchmark", 1.0, tenant_id="t1", provenance=[cid],
        )
        eng._record_retrieval_access([hit])
        changes_after = conn.total_changes
        # Write the count, without FTS5 delete+insert shadow table writes.
        assert 0 < changes_after - changes_before <= 5
        middle = eng._scan_oracle(filt)
        assert middle.evidence[key].metadata["lifecycle"]["access_count"] == 1
        assert middle.assertions is before.assertions
        eng._record_retrieval_access([sample_hit(aid, "likes oranges", 1.0, tenant_id="t1", kind="assertion")])
        after = eng._scan_oracle(filt)
        assert after.assertions[aid].access_count == 1 and after.evidence is middle.evidence
        assert not before.assertions[aid].access_count and "lifecycle" not in before.evidence[key].metadata
        with SqliteEngine(tmp_path / "store") as peer:
            persisted = peer._scan_oracle(filt)
            assert persisted.evidence[key].metadata == after.evidence[key].metadata
            assert persisted.assertions[aid].access_count == after.assertions[aid].access_count
        hits = eng.lexical_search("quantum latency", 5, filt)
        assert [h.id for h in hits] == [cid]


def test_sqlite_recall_observes_json_type_changes_from_a_peer(tmp_path):
    filt = {"tenant_id": "t1"}
    with SqliteEngine(tmp_path) as reader, SqliteEngine(tmp_path) as writer:
        def flag():
            [hit] = reader.lexical_search("terracotta", 1, filt)
            return hit.metadata["earned_autonomy"]["confirmed"]

        cid = seed_evidence(writer, "t1", "u1", "terracotta pot",
                            metadata={"earned_autonomy": {"confirmed": True}})
        assert flag() is True
        for replacement in (1, 1.0, True):
            assert writer.update_evidence_metadata("t1", cid, {"earned_autonomy": {"confirmed": replacement}})
            actual = flag()
            assert type(actual) is type(replacement) and actual == replacement


def test_graph_reuses_access_checks_across_reads_but_respects_a_peer_revocation(tmp_path, monkeypatch):
    checked = []
    check = LocalMemoryEngine._relation_security_verdict

    def track(engine, rel, **scope):
        checked.append(rel.id)
        return check(engine, rel, **scope)

    monkeypatch.setattr(LocalMemoryEngine, "_relation_security_verdict", track)
    with SqliteEngine(tmp_path) as eng, SqliteEngine(tmp_path) as peer:
        text = "apollo connects to artemis"
        cid = seed_evidence(eng, "t1", "u1", text, source_type="note", access_policy={"allow_principals": ["u1"]})
        rid = seed_relation(eng, "t1", "apollo", "connects_to", "artemis", source_evidence_cids=[cid])

        def lookup(owner):
            return [row.id for row in eng.graph_ppr(["apollo"], 1, tenant_id="t1", filt={"principal": owner})]

        assert lookup("u1") == [rid]
        eng._scan_oracle({"tenant_id": "t1", "branch": "main"})
        eng._record_retrieval_access([sample_hit(cid, text, 1.0, tenant_id="t1", provenance=[cid])])
        assert lookup("u1") == [rid]
        assert checked == [rid]
        assert lookup("u2") == []
        assert lookup("u1") == [rid]
        peer.forget("t1", cid)
        assert lookup("u1") == []


def test_learning_store_cow_isolation_and_rollback_safety(tmp_path):
    eng = SqliteEngine(tmp_path / "store")
    try:
        writer = LearningWriter(eng)
        store = writer.store
        writer.apply(
            "t1",
            "test_seed",
            lambda state: state["episodes"].__setitem__(
                "ep-1", {"episode_id": "ep-1", "status": "open", "tool_events": [{"k": 1}]}
            ),
        )
        snap = store.read("t1")
        assert snap["episodes"]["ep-1"]["status"] == "open"
        # Mutating returned snapshot must not leak into subsequent reads.
        snap["episodes"]["ep-1"]["status"] = "mutated-locally"
        snap["episodes"]["ep-1"]["tool_events"].append({"k": 2})

        fresh = store.read("t1")
        assert fresh["episodes"]["ep-1"]["status"] == "open"
        assert fresh["episodes"]["ep-1"]["tool_events"] == [{"k": 1}]

        # Failed mutation inside apply must roll back cleanly and not poison cache.
        try:
            def failing(state):
                state["episodes"]["ep-1"]["status"] = "corrupted"
                raise RuntimeError("boom")

            writer.apply("t1", "test_fail", failing)
        except RuntimeError:
            pass
        after_fail = store.read("t1")
        assert after_fail["episodes"]["ep-1"]["status"] == "open"
    finally:
        eng.close()


def test_scoped_query_embedding_inflight_dedup_and_prefetch():
    import pytest

    calls = 0
    started = threading.Event()
    release = threading.Event()

    @dataclass
    class SlowEmbedder:
        dims: int = 4
        name: str = "slow-test"
        query_prefix: str = "q: "

        def embed_query(self, text: str) -> list[float]:
            nonlocal calls
            calls += 1
            started.set()
            release.wait(timeout=2.0)
            return [1.0, 0.0, 0.0, 0.0]

        def embed(self, text: str) -> list[float]:
            return self.embed_query(text)

        def embed_sensitive(self, text: str) -> list[float]:
            return self.embed_query(text)

    slow = SlowEmbedder()
    provider = ScopedQueryEmbeddingProvider(slow)
    results: list[list[float]] = []

    def worker():
        results.append(provider.embed_query("shared query"))

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    assert started.wait(timeout=1.0)
    try:
        # A short-budget waiter must not inherit the first client's deadline
        # or cancel the answer still needed by a third client.
        slow.timeout_seconds = 0.01
        with pytest.raises(TimeoutError):
            provider.embed_query("shared query")
        slow.timeout_seconds = 2
        t2.start()
    finally:
        release.set()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)

    assert calls == 1
    assert len(results) == 2
    assert results[0] == [1.0, 0.0, 0.0, 0.0]
    assert results[1] == [1.0, 0.0, 0.0, 0.0]

    # Prefetch populates cache asynchronously for subsequent foreground lookup.
    provider.prefetch_query("prefetched query")
    vec = provider.embed_query("prefetched query")
    assert vec == [1.0, 0.0, 0.0, 0.0]
    assert calls == 2


def test_switching_embedding_services_retires_completed_and_inflight_queries():
    from concurrent.futures import ThreadPoolExecutor

    started, release = threading.Event(), threading.Event()

    @dataclass
    class Model:
        value: float
        model = "same-id"
        dims = 1

        def embed_sensitive(self, text):
            if self.value == 1 and text == "pending":
                started.set()
                assert release.wait(5)
            return [self.value]

    scoped = ScopedQueryEmbeddingProvider(Model(1))
    assert scoped.embed_query("cached") == [1]
    with ThreadPoolExecutor() as pool:
        old = pool.submit(scoped.embed_query, "pending")
        try:
            assert started.wait(5)
            scoped.provider = Model(2)
            assert scoped.embed_query("cached") == [2]
            assert pool.submit(scoped.embed_query, "pending").result(2) == [2]
        finally:
            release.set()
        assert old.result(2) == [1]
        assert scoped.embed_query("pending") == [2]


def test_queued_prefetch_stays_with_its_provider_and_never_blocks_foreground(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from mnemosyne.hosts import query_embedding

    from functools import partial
    from types import SimpleNamespace

    jobs, sent = [], []
    queue = SimpleNamespace(submit=lambda f, *a, **kw: jobs.append(partial(f, *a, **kw)))
    monkeypatch.setattr(query_embedding, "ThreadPoolExecutor", lambda **kwargs: queue)

    def model(name):
        return SimpleNamespace(model=name, dims=1, embed_sensitive=lambda text: sent.append((name, text)) or [1.0])

    scoped = ScopedQueryEmbeddingProvider(model("local"))
    for _ in range(12):
        scoped.prefetch_query("private")
    scoped.prefetch_query("interactive")
    with ThreadPoolExecutor() as foreground:
        answer = foreground.submit(scoped.embed_query, "interactive")
        try:
            assert answer.result(2) == [1.0]
            scoped.provider = model("replacement")
        finally:
            for run in jobs:
                run()
    assert sent == [("local", "interactive")]
    assert len(jobs) == 2


def test_passage_graph_lazy_stats_materializes_on_demand():
    texts = [
        "alpha beta gamma delta epsilon",
        "alpha beta zeta eta theta",
    ]
    index = PassageIndex(texts)
    graph = index.passage_graph
    assert len(graph._pending_stats) == 2
    assert graph._total_passages == 2
    # Calling statistical methods lazily materializes identical IDF and co-occurrences.
    eager = PassageGraph(lazy_stats=False)
    for rec in graph._passage_records.values():
        eager.add_passage(rec)
    assert graph.get_live_idf("alpha") == eager.get_live_idf("alpha")
    assert not graph._pending_stats
    assert graph.get_corpus_cooccurrences("alpha") == eager.get_corpus_cooccurrences("alpha")


def test_readonly_custody_honors_monkeypatched_get_evidence_and_empty_policy():
    eng = LocalMemoryEngine()
    cid = seed_evidence(eng, "t1", "u1", "visible note", source_type="note")
    called = 0
    orig = eng.get_evidence

    def spy(tenant_id, item_cid, branch="main"):
        nonlocal called
        called += 1
        return orig(tenant_id, item_cid, branch)

    eng.get_evidence = spy
    assert _evidence_sources_readable(
        eng,
        [(cid, None, False)],
        tenant_id="t1",
        branch="main",
        filt={"tenant_id": "t1"},
        policy=OperatingPolicy(),
    )
    assert called == 1

    # Verify empty-policy fast path in may_read_item matches security rules.
    assert may_read_item(
        item_tenant_id="t1", sensitivity=1, access_policy={}, context={"tenant_id": "t1"}, policy_max_sensitivity=2
    ).allowed
    assert not may_read_item(
        item_tenant_id="t1", sensitivity=2, access_policy={}, context={"tenant_id": "t1", "role": "operator"}, policy_max_sensitivity=3
    ).allowed
    assert not may_read_item(
        item_tenant_id="t1", sensitivity=0, access_policy={}, context={"tenant_id": "other"}, policy_max_sensitivity=2
    ).allowed
