"""Focused regressions for the sqlite-engine improvement batch."""

from __future__ import annotations

import sqlite3
import struct
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest

from mnemosyne.retrieval import HashingEmbeddingProvider
from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Assertion, Evidence, Hit
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import sql_reads, trace_sql

TENANT = "tenant-mem-sqlite"
USER = "user-mem-sqlite"
FILT = {"tenant_id": TENANT, "branch": "main"}


def _evidence(text: str, **kwargs) -> Evidence:
    return Evidence(
        tenant_id=TENANT,
        user_id=USER,
        actor="user",
        source_type="chat",
        content=text,
        trust_tier=0,
        access_policy={"tenant": TENANT},
        **kwargs,
    )


def _seed(engine, count: int = 12, *, embedded: bool = False) -> list[str]:
    cids = []
    for i in range(count):
        text = f"Note {i}: the helios launch checklist item {i} covers topic{i % 4}."
        vector = engine.adapters.embedding.embed(text) if embedded else None
        cids.append(engine.append_evidence(_evidence(text, embedding=vector)))
    return cids


def _sig(hits) -> list[tuple]:
    return [(h.id, struct.pack("<d", h.score), h.channel) for h in hits]


def test_live_copy_probe_uses_index_and_old_stores_gain_it(tmp_path: Path) -> None:
    engine = SqliteEngine(tmp_path)
    conn = engine._connect(TENANT)
    plan = " ".join(
        row[3]
        for row in conn.execute(
            "EXPLAIN QUERY PLAN SELECT 1 FROM evidence WHERE tenant_id = 't' AND cid = 'x' "
            "AND erased = 0 LIMIT 1"
        )
    )
    assert "evidence_tenant_cid_live_idx" in plan, plan
    with conn:
        conn.execute("DROP INDEX evidence_tenant_cid_live_idx")
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_fast_stamp', '20261122:1')"
        )
    engine.close()
    reopened = SqliteEngine(tmp_path)
    try:
        assert reopened._connect(TENANT).execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'evidence_tenant_cid_live_idx'"
        ).fetchone()
    finally:
        reopened.close()


@pytest.mark.parametrize("async_mode", ["0", "1"])
def test_contended_read_neither_stalls_nor_loses_access_marks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, async_mode: str
) -> None:
    from mnemosyne.sqlite_schema import pack_embedding

    monkeypatch.setenv("MNEMOSYNE_ASYNC_ACCESS_TRACKING", async_mode)
    engine = SqliteEngine(tmp_path)
    try:
        _seed(engine)
        conn = engine._connect(TENANT)
        blob = pack_embedding([0.25, 0.5, 0.75], dtype="f32")
        with conn:
            conn.execute("UPDATE evidence SET embedding = ?", (blob,))
        db_file = conn.execute("PRAGMA database_list").fetchone()[2]
        holder = sqlite3.connect(db_file, isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        try:
            returned = set()
            for _ in range(2):  # the second call proves no worker parks on the engine lock
                started = time.monotonic()
                result = engine.retrieve("helios launch checklist", TENANT)
                assert result.hits
                assert time.monotonic() - started < 1.0
                returned.update(hit.id for hit in result.hits)
        finally:
            holder.rollback()
            holder.close()
        engine.flush_access_tracking()
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        counts = dict(conn.execute(
            "SELECT cid, json_extract(metadata, '$.lifecycle.access_count') FROM evidence "
            "WHERE json_extract(metadata, '$.lifecycle.access_count') IS NOT NULL"
        ))
        assert counts == dict.fromkeys(returned, 2)
        assert {row[0] for row in conn.execute("SELECT embedding FROM evidence")} == {blob}
    finally:
        engine.close()


@pytest.mark.parametrize("edit_after_return", [False, True])
def test_async_access_counts_distinct_reads_of_original_sources(tmp_path, monkeypatch, edit_after_return):
    monkeypatch.setenv("MNEMOSYNE_ASYNC_ACCESS_TRACKING", "1")
    engine = SqliteEngine(tmp_path)
    release = threading.Event()
    worker = engine._async_access_worker_loop

    def delayed(q):
        release.wait(5)  # Force all three requests into one transaction.
        worker(q)

    monkeypatch.setattr(engine, "_async_access_worker_loop", delayed)
    try:
        a, b, other = _seed(engine, 3)
        aid = engine.upsert_assertion(_assertion([a, b]))
        direct = Hit(a, "evidence", TENANT, "main", "helios", 1., "lexical", [a])
        derived = Hit(aid, "assertion", TENANT, "main", "tracks", 1., "lexical")
        for request in ([direct, direct], [direct, derived, derived], [derived]):
            engine._record_retrieval_access(request)
        if edit_after_return:
            direct.id = other
            direct.provenance[:] = [other]
            derived.id = "missing"
        release.set()
        engine.flush_access_tracking()
        assert [
            engine.get_evidence(TENANT, cid).metadata.get("lifecycle", {}).get("access_count", 0)
            for cid in (a, b, other)
        ] == [3, 2, 0]
        assert engine._connect(TENANT).execute(
            "SELECT access_count FROM assertions WHERE id=?", (aid,)
        ).fetchone()[0] == 3
    finally:
        release.set()
        engine.close()


def test_timed_out_access_worker_cannot_reopen_closed_store(tmp_path, monkeypatch):
    monkeypatch.setenv("MNEMOSYNE_ASYNC_ACCESS_TRACKING", "1")
    engine = SqliteEngine(tmp_path)
    cid, = _seed(engine, 1)
    hits = engine.lexical_search("helios", 1, FILT)
    try:
        # Hold the database lock across shutdown and simulate the join timing out.
        with engine._lock:
            engine._record_retrieval_access(hits)
            worker = engine._async_access_thread
            join = worker.join
            monkeypatch.setattr(worker, "join", lambda timeout: join(0))
            engine.close()
        join(5)
        assert not worker.is_alive()
        assert not engine._connections
        assert engine.metrics.counters["sqlite.access_tracking.dropped"] == 1
        assert "lifecycle" not in engine.get_evidence(TENANT, cid).metadata
    finally:
        engine.close()


class _RecordingFilter(dict):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.read: set[str] = set()

    def get(self, key, default=None):
        self.read.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.read.add(key)
        return super().__getitem__(key)

    def __contains__(self, key) -> bool:
        self.read.add(key)
        return super().__contains__(key)


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_ranking_only_filter_keys_share_the_candidate_memo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from mnemosyne.engine import _CANDIDATE_CONTEXT_IGNORED

    engine = LocalMemoryEngine() if kind == "local" else SqliteEngine(tmp_path)
    _seed(engine, 4)
    oracle = engine if kind == "local" else engine._scan_oracle(dict(FILT))
    scans = []
    real = LocalMemoryEngine._candidate_hits_uncached

    def counting(self, filt, **kwargs):
        scans.append(filt)
        return real(self, filt, **kwargs)

    monkeypatch.setattr(LocalMemoryEngine, "_candidate_hits_uncached", counting)
    base = oracle._candidate_templates(dict(FILT))
    for key in sorted(_CANDIDATE_CONTEXT_IGNORED):
        assert oracle._candidate_templates({**FILT, key: "variant"}) is base, key
    assert len(scans) == 1
    for key, value in [("role", "admin"), ("user_id", "u2"), ("max_sensitivity", 0),
                       ("include_quarantined", True), ("query_mode", "passages"),
                       ("include_synthesized", True), ("_exclude_operational_evidence", True)]:
        oracle._candidate_templates({**FILT, key: value})
    assert len(scans) == 8
    recorder = _RecordingFilter(FILT)
    real(oracle, recorder)
    assert not recorder.read & _CANDIDATE_CONTEXT_IGNORED


def _dense_engine(root: Path) -> SqliteEngine:
    from dataclasses import replace

    engine = SqliteEngine(root)
    engine.adapters = replace(
        engine.adapters, embedding=HashingEmbeddingProvider(dims=64), embed_missing_on_read=False
    )
    return engine


def test_switch_to_provider_with_same_space_keeps_its_own_width_rules(tmp_path):
    from dataclasses import replace

    class CompatibleProvider(HashingEmbeddingProvider):
        def embed(self, text):
            return [1.0, 0.0]

    with _dense_engine(tmp_path) as engine:
        cid = engine.append_evidence(_evidence("orbit", embedding=[1.0, 0.0]))
        assert not engine.vector_search("orbit", 1, FILT)
        engine.adapters = replace(engine.adapters, embedding=CompatibleProvider(dims=64))
        hit, = engine.vector_search("orbit", 1, FILT)
        assert hit.id == cid and hit.score == 1.0 and hit.metadata["stored_embedding_used"]


@pytest.mark.parametrize("legacy", [None, "other-space", "other-width"])
def test_sparse_reads_match_cold_scans_after_insert_and_backfill(tmp_path, monkeypatch, legacy):
    from mnemosyne import text

    if not hasattr(text.NATIVE, "NativeHashingIndex"):
        pytest.skip("requires native sparse index")
    engine = SqliteEngine(tmp_path)

    def compare():
        hits = engine.vector_search("orbit checklist", 200, FILT)
        with monkeypatch.context() as plain:
            plain.setenv("MNEMOSYNE_CANDIDATE_MEMO", "0")
            assert _sig(hits) == _sig(engine.vector_search("orbit checklist", 200, FILT))
        assert hits
        return hits

    try:
        cids = _seed(engine, 140)
        if legacy:
            vector = engine.adapters.embedding.embed("unrelated material")
            meta = {"embedding_space": "former-embedder"} if legacy == "other-space" else {}
            obsolete = engine.append_evidence(_evidence(
                "checklist café 北京", metadata=meta, embedding=vector if meta else vector[:-1],
            ))
        before = compare()
        if legacy:
            assert any(h.id == obsolete and not h.metadata["stored_embedding_used"] for h in before)
        oracle, blobs = engine._scan_oracle(FILT, with_blobs=True)
        assert not blobs and not oracle._packed_dense_cache
        with monkeypatch.context() as check:
            project = text.hashing_index_rows

            def project_delta(rows, dims):
                assert len(rows) == 1
                return project(rows, dims)

            check.setattr(text, "hashing_index_rows", project_delta)
            extra = engine.append_evidence(_evidence("orbit checklist"))
            assert compare()[0].id == extra
        vec = engine.adapters.embedding.embed("orbit checklist")
        assert engine.set_evidence_embedding(TENANT, cids[0], vec)
        backfilled = compare()[0]
        assert backfilled.id == cids[0] and backfilled.metadata["stored_embedding_used"]
        _, blobs = engine._scan_oracle(FILT, with_blobs=True)
        assert len(blobs) == 1 and next(iter(blobs.values()))
    finally:
        engine.close()


def test_filter_variants_share_one_packed_dense_buffer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mnemosyne import text as text_kernels

    if text_kernels.NATIVE is None:
        pytest.skip("packed dense cache is native-only")
    engine = _dense_engine(tmp_path)
    _seed(engine, 30, embedded=True)
    variants = [dict(FILT), {**FILT, "session_id": "s1"}, {**FILT, "session_id": "s2"},
                {**FILT, "agent_id": "x"}]
    got = [_sig(engine.vector_search("helios checklist topic2", 10, f)) for f in variants]
    assert all(len(hits) == 10 for hits in got)
    oracle = engine._scan_oracle(dict(FILT))
    buffers = {id(v.data) for v in oracle._packed_dense_cache.values()}
    assert all(len(v.data) == 30 * 64 * 8 for v in oracle._packed_dense_cache.values())
    assert len(oracle._packed_dense_cache) == len(variants) and len(buffers) == 1
    engine.close()
    monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "0")
    fresh = _dense_engine(tmp_path)
    try:
        assert got == [_sig(fresh.vector_search("helios checklist topic2", 10, f)) for f in variants]
    finally:
        fresh.close()


@pytest.mark.parametrize("method", ["lexical_search", "vector_search"])
def test_expiry_cannot_reuse_scores_from_a_discarded_candidate_list(
    tmp_path, monkeypatch, expiry_clock, method,
):
    import mnemosyne.sqlite_engine as sqlite_module

    monkeypatch.setattr(sqlite_module, "_FTS5_BYPASS_THRESHOLD", 1)
    # Simulate the allocator reusing a list's address after its deadline passes.
    monkeypatch.setattr(sqlite_module, "id", lambda x: 1 if isinstance(x, list) else id(x), raising=False)
    engine = _dense_engine(tmp_path)
    search = getattr(engine, method)
    expires = expiry_clock[0] + timedelta(hours=1)
    try:
        for i, text in enumerate(["temporary material " * 50, "orchard", "trees", "soil", "fruit"]):
            row = _evidence(text, embedding=engine.adapters.embedding.embed(text))
            if i == 0:
                row.access_policy["expires_at"] = expires.isoformat()
            engine.append_evidence(row)
        assert search("orchard", 5, FILT)
        expiry_clock[0] = expires
        after = search("orchard", 5, FILT)
        monkeypatch.setenv("MNEMOSYNE_CANDIDATE_MEMO", "0")
        fresh = search("orchard", 5, FILT)
        assert fresh and fresh[0].text == "orchard"
        assert _sig(after) == _sig(fresh)
    finally:
        engine.close()


def test_sqlite_passage_search_clones_only_the_returned_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mnemosyne.engine as engine_module

    engine = SqliteEngine(tmp_path)
    try:
        _seed(engine, 40)
        filt = {**FILT, "query_mode": "passages"}
        first = engine.lexical_search("helios launch checklist", 5, filt)
        clones = []
        real_clone = engine_module._clone_candidate_hit
        monkeypatch.setattr(
            engine_module, "_clone_candidate_hit", lambda hit: clones.append(hit) or real_clone(hit)
        )
        again = engine.lexical_search("helios launch checklist", 5, filt)
        assert len(clones) == len(again) == 5
        again[0].metadata["poisoned"] = True
        assert "poisoned" not in engine.lexical_search("helios launch checklist", 5, filt)[0].metadata
        assert _sig(again) == _sig(first)
    finally:
        engine.close()


def test_entity_context_skips_rows_that_name_no_entity_before_reading_evidence() -> None:
    from mnemosyne.entity_context import build_entity_context

    engine = LocalMemoryEngine()
    cid = engine.append_evidence(_evidence("I like quiet mornings."))
    source = engine.get_evidence(TENANT, engine.append_evidence(_evidence("Sounds good.")))
    row = {
        "id": "a1", "user_id": USER, "branch": "main", "status": "active", "predicate": "likes",
        "subject": "user", "object": "quiet mornings", "source_evidence_cids": [cid],
        "access_policy": {"tenant": TENANT}, "sensitivity": 0,
        "calibration": {"epistemic_class": "direct_user", "entity_mentions": [],
                        "source_spans": [{"cid": cid, "start": 0, "end": 6, "quote": "I like"}]},
    }
    reads = []
    real = engine.get_evidence
    engine.get_evidence = lambda *a, **kw: reads.append(a) or real(*a, **kw)
    context = build_entity_context(
        engine, source, {"assertions": [row], "evidence": []}, eligible=lambda _ev: True
    )
    assert reads == [] and context["entities"] == {} and context["focus"] == []


def test_bm25_stats_cache_is_bit_identical_and_skips_retokenizing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mnemosyne import text as text_module

    texts = [f"The helios launch {i} slipped to week {i % 3} after review." for i in range(20)]
    cache: dict = {}
    baseline = text_module.bm25_lexical_scan("helios launch review", texts)
    assert text_module.bm25_lexical_scan("helios launch review", texts, stats_cache=cache) == baseline
    assert text_module.bm25_corpus_avg_doc_len(texts, stats_cache=cache) == (
        text_module.bm25_corpus_avg_doc_len(texts)
    )
    text_module._bm25_doc_stats.cache_clear()
    calls = []
    real = text_module.tokenize
    monkeypatch.setattr(text_module, "tokenize", lambda t: calls.append(t) or real(t))
    text_module.bm25_lexical_scan("helios slipped", texts, stats_cache=cache)
    assert len(calls) == 1  # the query only


def test_dense_match_skips_the_fts_prefilter_with_identical_scores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mnemosyne.sqlite_engine as sqlite_module

    monkeypatch.setattr(sqlite_module, "_FTS5_BYPASS_THRESHOLD", 1)
    engine = SqliteEngine(tmp_path)
    local = LocalMemoryEngine()
    try:
        for i in range(12):
            text = f"Note {i}: the helios launch checklist." if i < 9 else f"Note {i}: orchard."
            engine.append_evidence(_evidence(text))
            local.append_evidence(_evidence(text))
        used = []
        real = SqliteEngine._fts_candidate_cids_clauses
        monkeypatch.setattr(
            SqliteEngine, "_fts_candidate_cids_clauses",
            lambda self, *a: used.append(a) or real(self, *a),
        )
        dense = engine.lexical_search("helios checklist", 10, dict(FILT))
        assert not used and _sig(dense) == _sig(local.lexical_search("helios checklist", 10, dict(FILT)))
        rare = engine.lexical_search("orchard", 10, dict(FILT))
        assert used and _sig(rare) == _sig(local.lexical_search("orchard", 10, dict(FILT)))
        oracle = engine._scan_oracle(dict(FILT))
        assert any("orchard" in text for text in oracle._bm25_stats_cache.counts)
        erased_text = rare[0].text
        assert any(erased_text in text for text in oracle._bm25_stats_cache.counts)
        engine.forget(TENANT, rare[0].id)
        engine.lexical_search("orchard", 10, dict(FILT))
        oracle = engine._scan_oracle(dict(FILT))
        assert not any(erased_text in text for text in oracle._bm25_stats_cache.counts)
    finally:
        engine.close()


def test_warm_lexical_search_keeps_exact_scoped_scores_across_writes(tmp_path, monkeypatch):
    from mnemosyne import text
    from mnemosyne import sqlite_engine

    # Cross both the native threshold and the FTS threshold with a small fixture.
    monkeypatch.setattr(sqlite_engine, "_FTS5_BYPASS_THRESHOLD", 100)
    db = SqliteEngine(tmp_path)
    local = LocalMemoryEngine()
    alice = dict(FILT, user_id="alice", principal="alice")
    bob = dict(FILT, user_id="bob", principal="bob")

    def append(note, owner):
        row = _evidence(note)
        row.access_policy["allow_principals"] = [owner]
        cid = db.append_evidence(row)
        assert local.append_evidence(row) == cid
        return cid

    def compare(query, scope, *, warm=False):
        with monkeypatch.context() as pure:
            pure.setattr(text, "NATIVE", None)
            expected = local.lexical_search(query, 20, scope)
        with monkeypatch.context() as check:
            if warm and hasattr(text.NATIVE, "NativeBM25Index"):
                check.setattr(text, "bm25_lexical_scan", lambda *a, **kw: pytest.fail("rescanned corpus"))
            actual = db.lexical_search(query, 20, scope)
        assert _sig(actual) == _sig(expected)
        return [hit.id for hit in actual]

    def cached_added_text():
        stats = db._scan_oracle(alice)._bm25_stats_cache
        return any("rareterm orchard" in key for keys in (stats.counts, stats.ids) for key in keys)

    try:
        for i in range(140):
            append(f"Build {i} garden 東京 api_port " + "orchard " * (i % 4), "alice")
        hidden = append("rareterm garden", "bob")
        assert compare("orchard orchard", alice)
        assert compare("rareterm", bob) == [hidden]
        assert not compare("rareterm", alice)
        assert compare("garden 東京 api_port", alice, warm=True)
        added = append("rareterm orchard", "alice")
        assert compare("rareterm", alice) == [added]
        assert cached_added_text()
        for engine in (local, db):
            engine.forget(TENANT, added)
        assert not compare("rareterm", alice)
        assert not cached_added_text()
        assert compare("rareterm", bob) == [hidden]
    finally:
        db.close()


def _revision(conn) -> tuple[int, int]:
    rev = conn.execute("SELECT revision FROM memory_source_revisions").fetchone()
    return (rev[0] if rev else 0), conn.execute("SELECT count(*) FROM memory_source_changes").fetchone()[0]


def test_access_marks_are_not_source_changes_but_real_updates_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MNEMOSYNE_ASYNC_ACCESS_TRACKING", "0")
    engine = SqliteEngine(tmp_path)
    other = None
    try:
        cids = _seed(engine)
        conn = engine._connect(TENANT)
        before_read = _revision(conn)
        engine.retrieve("helios launch checklist", TENANT)  # first access adds the lifecycle key
        assert _revision(conn) == before_read
        for _ in range(3):
            result = engine.retrieve("helios launch checklist", TENANT)
        assert _revision(conn) == before_read
        hit = next(h for h in result.hits if h.kind == "evidence")
        assert hit.metadata["lifecycle"]["access_count"] == 3  # oracle exact: marks before this read
        stored = conn.execute(
            "SELECT json_extract(metadata, '$.lifecycle.access_count') FROM evidence WHERE cid = ?",
            (hit.id,),
        ).fetchone()[0]
        assert stored == 4
        # A second engine on the same store does not rehydrate after many foreign reads.
        other = SqliteEngine(tmp_path)
        other.retrieve("helios launch checklist", TENANT, record_access=False)
        for _ in range(10):
            engine.retrieve("helios launch checklist", TENANT)
        hydrations = []
        real = SqliteEngine._hydrate_scan_oracle
        monkeypatch.setattr(
            SqliteEngine, "_hydrate_scan_oracle", lambda self, f: hydrations.append(f) or real(self, f)
        )
        other.retrieve("helios launch checklist", TENANT, record_access=False)
        assert hydrations == []
        # Real changes still count: re-embed, non-lifecycle metadata, malformed metadata, forget.
        rev = _revision(conn)
        engine.update_evidence_metadata(TENANT, cids[0], {"lifecycle": {"tier": "verbatim", "must_keep": True}})
        assert _revision(conn) > rev
        rev = _revision(conn)
        engine.set_evidence_embedding(TENANT, cids[0], [0.1, 0.2, 0.3])
        assert _revision(conn) > rev
        rev = _revision(conn)
        engine.forget(TENANT, cids[2])
        assert _revision(conn) > rev
        rev = _revision(conn)
        with conn:
            conn.execute("UPDATE evidence SET metadata = 'not json' WHERE cid = ?", (cids[1],))
        assert _revision(conn) > rev
    finally:
        engine.close()
        if other is not None:
            other.close()


def test_access_marks_preserve_old_readers_without_rereading_content_or_vectors(tmp_path, monkeypatch):
    monkeypatch.delenv("MNEMOSYNE_ASYNC_ACCESS_TRACKING", raising=False)
    engine = SqliteEngine(tmp_path)
    try:
        cids = _seed(engine, 40, embedded=True)
        aid = engine.upsert_assertion(_assertion(cids[:1], obj="preflight"))
        hits = engine.lexical_search("helios", 10, FILT)
        assert len(hits) == 10
        old = engine._scan_oracle(FILT)
        with trace_sql(engine, TENANT) as trace:
            for _ in range(2):
                assert engine._record_retrieval_access(hits)["evidence"] == 10
        new = engine._scan_oracle(FILT)
        touched = {h.id for h in hits}
        assert not any(h.metadata.get("lifecycle") for h in old._candidate_hits(FILT))
        assert {h.id: h.metadata.get("lifecycle", {}).get("access_count", 0)
                for h in new._candidate_hits(FILT) if h.kind == "evidence"} == {cid: 2 * (cid in touched) for cid in cids}
        reads = sql_reads(trace, "evidence")
        assert len(reads) == 2 and all(q.startswith("select cid, metadata from ") for q in reads)
        # Appending a note shifts the assertion to the right. Update both independently.
        fresh = engine.append_evidence(_evidence("New launch plans."))
        shifted = engine._scan_oracle(FILT)._candidate_templates(FILT)
        assert [h.id for h in shifted[-2:]] == [fresh, aid]
        engine._record_retrieval_access(shifted[-2:])
        note, assertion = engine._scan_oracle(FILT)._candidate_templates(FILT)[-2:]
        assert note.metadata["lifecycle"]["access_count"] == assertion.metadata["access_count"] == 1
        assert not shifted[-2].metadata.get("lifecycle") and not shifted[-1].metadata["access_count"]
    finally:
        engine.close()


def test_access_marks_respect_caller_rollback(tmp_path, monkeypatch):
    monkeypatch.delenv("MNEMOSYNE_ASYNC_ACCESS_TRACKING", raising=False)
    engine = SqliteEngine(tmp_path)
    try:
        cid, = _seed(engine, 1)
        hits = engine.lexical_search("helios", 1, FILT)
        conn = engine._connect(TENANT)
        conn.execute("BEGIN IMMEDIATE")
        assert engine._record_retrieval_access(hits) == {"assertions": 0, "evidence": 1}
        assert conn.in_transaction
        conn.rollback()
        assert "lifecycle" not in engine.get_evidence(TENANT, cid).metadata
        assert "lifecycle" not in engine.lexical_search("helios", 1, FILT)[0].metadata
    finally:
        engine.close()


def test_unfiltered_source_update_triggers_are_replaced_on_open(tmp_path: Path) -> None:
    engine = SqliteEngine(tmp_path)
    conn = engine._connect(TENANT)
    with conn:
        for table in ("evidence", "assertions"):
            conn.execute(f"DROP TRIGGER memory_source_{table}_update")
            conn.execute(
                f"CREATE TRIGGER memory_source_{table}_update AFTER UPDATE ON {table} BEGIN "
                "INSERT INTO memory_source_revisions VALUES (NEW.tenant_id, 1) "
                "ON CONFLICT(tenant_id) DO UPDATE SET revision = revision + 1; END"
            )
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_fast_stamp', '20261204:1')"
        )
    engine.close()
    reopened = SqliteEngine(tmp_path)
    try:
        for table in ("evidence", "assertions"):
            sql = reopened._connect(TENANT).execute(
                "SELECT sql FROM sqlite_master WHERE name = ?", (f"memory_source_{table}_update",)
            ).fetchone()[0]
            assert " WHEN " in sql
    finally:
        reopened.close()


_Q = "helios launch checklist topic1"
_VARIANTS = [
    dict(FILT),
    {**FILT, "query_mode": "passages"},
    {**FILT, "include_synthesized": True},
    {**FILT, "_exclude_operational_evidence": True},
]


def _results(engine) -> list:
    return [
        (_sig(engine.vector_search(_Q, 12, f)), _sig(engine.lexical_search(_Q, 12, f)))
        for f in _VARIANTS
    ]


def _caches(engine) -> list:
    oracle = engine._scan_oracle(dict(FILT))
    templates = oracle._candidate_templates(dict(FILT))
    packed = [
        (v.indices, v.stored, v.data) for k, v in oracle._packed_dense_cache.items()
        if k[0] == templates.index_token and v is not None
    ]
    return [[(t.id, t.kind, t.text, t.metadata) for t in templates], packed]


def _assertion(cids, obj="helios", predicate="tracks") -> Assertion:
    return Assertion(
        tenant_id=TENANT, subject="user", predicate=predicate, object=obj, user_id=USER,
        source_evidence_cids=list(cids), status="active", access_policy={"tenant": TENANT},
    )


def _write(engine, case: str, cids: list[str]) -> str | None:
    if case == "evidence":
        text = "Fresh helios launch checklist topic1 addendum."
        engine.append_evidence(_evidence(text, embedding=engine.adapters.embedding.embed(text)))
    elif case == "capture":
        cid = engine.append_evidence(_evidence("I own the helios launch checklist topic1 now."))
        engine.upsert_assertion(_assertion([cid]))
    elif case == "summary":
        engine.append_evidence(_evidence(
            "Summary: helios launch checklist topic1 items.", metadata={
                "summary": {"source_evidence_cids": cids[:2]}}))
    elif case == "expiry":
        engine.append_evidence(Evidence(
            tenant_id=TENANT, user_id=USER, actor="user", source_type="chat",
            content="Temporary helios launch checklist topic1 pass.", trust_tier=0,
            access_policy={"tenant": TENANT, "expires_at": "2099-01-01T00:00:00+00:00"}))
    elif case == "over_trust":
        engine.append_evidence(Evidence(
            tenant_id=TENANT, user_id=USER, actor="web", source_type="web",
            content="Untrusted helios launch checklist topic1 claim.", trust_tier=4,
            access_policy={"tenant": TENANT}))
    elif case == "width":
        engine.append_evidence(_evidence(
            "Odd width helios launch checklist topic1.", embedding=[0.1, 0.2, 0.3]))
    elif case == "tie":
        engine.append_evidence(Evidence(
            tenant_id=TENANT, user_id=USER, actor="user", source_type="note",
            content=engine.get_evidence(TENANT, cids[1]).content, trust_tier=0,
            access_policy={"tenant": TENANT}))
    elif case == "precited":
        return engine.append_evidence(_evidence("Precited helios launch checklist topic1 fact."))
    elif case == "forget":
        cid = engine.append_evidence(_evidence("Secret helios launch checklist topic1 detail."))
        assert any("Secret helios" in t[2] for t in _caches(engine)[0])  # carried by insert
        engine.forget(TENANT, cid)
    return None


@pytest.mark.parametrize(
    "case", ["evidence", "capture", "summary", "expiry", "over_trust", "width", "tie",
             "precited", "forget"],
)
def test_insert_only_delta_carries_templates_and_packed_buffer_byte_identically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    engine = _dense_engine(tmp_path)
    cids = _seed(engine, 16, embedded=True)
    engine.upsert_assertion(_assertion(cids[:1], obj="topic1 owner", predicate="owns"))
    if case == "precited":
        probe = LocalMemoryEngine()
        future = probe.append_evidence(_evidence("Precited helios launch checklist topic1 fact."))
        engine.upsert_assertion(_assertion([future], obj="precited fact", predicate="noted"))
    _results(engine)  # warm every memo variant and its packed buffer
    before = engine._scan_oracle(dict(FILT))
    deadline_before = next(iter(before._candidate_memo.values()))[0]
    scans = []
    real = LocalMemoryEngine._candidate_hits_uncached

    def counting(self, filt, **kwargs):
        if kwargs.get("evidence_items") is None and kwargs.get("assertion_items") is None:
            scans.append(filt)
        return real(self, filt, **kwargs)

    monkeypatch.setattr(LocalMemoryEngine, "_candidate_hits_uncached", counting)
    packs = []
    real_pack = SqliteEngine._packed_embedding_for_template
    monkeypatch.setattr(
        SqliteEngine, "_packed_embedding_for_template",
        lambda self, *a, **kw: packs.append(a) or real_pack(self, *a, **kw),
    )
    _write(engine, case, cids)
    patched = _results(engine)
    assert all(dense and lexical for dense, lexical in patched)
    if case not in {"precited", "forget", "width"}:
        assert len(packs) <= 2 * len(_VARIANTS)  # only the new rows were packed
    patched_caches = _caches(engine)
    assert engine._scan_oracle(dict(FILT)) is not before
    if case in {"precited", "forget"}:
        assert scans  # an existing row's custody may flip, or an update happened: full rebuild
    else:
        assert scans == []
    if case == "expiry":
        oracle = engine._scan_oracle(dict(FILT))
        deadlines = [d for d, _ in oracle._candidate_memo.values()]
        assert deadline_before is None and all(d is not None for d in deadlines)
    monkeypatch.setattr(LocalMemoryEngine, "_candidate_hits_uncached", real)
    fresh = _dense_engine(tmp_path)
    try:
        assert patched == _results(fresh)
        assert patched_caches == _caches(fresh)
    finally:
        fresh.close()
        engine.close()
    if case == "forget":
        assert not any("Secret helios" in t[2] for t in patched_caches[0])
    if case == "precited":
        assert any(t[2] == "user noted precited fact" for t in patched_caches[0])


def test_decoding_stored_vectors_does_not_force_another_candidate_scan(tmp_path, monkeypatch):
    from mnemosyne import text

    monkeypatch.setattr(text, "NATIVE", None)
    engine = _dense_engine(tmp_path)
    try:
        cids = _seed(engine, 12, embedded=True)
        oracle = engine._scan_oracle(FILT)
        before = oracle._candidate_templates(FILT)
        hits = engine.vector_search("helios launch", 12, FILT)
        assert {h.id for h in hits if h.metadata.get("stored_embedding_used")} == set(cids)
        assert oracle._candidate_templates(FILT) is before
    finally:
        engine.close()
