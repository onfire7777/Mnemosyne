from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import sql_reads, seed_evidence, trace_sql


def _pg_dsn() -> str:
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
    pytest.importorskip("psycopg")
    return dsn


@pytest.fixture(params=["local", "sqlite", "postgres"])
def engine_tenant(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[Any, str]:
    tenant = f"t-sw-es-{request.param}-{uuid4()}"
    if request.param == "local":
        return LocalMemoryEngine(store_path=tmp_path / "store.json"), tenant
    if request.param == "sqlite":
        return SqliteEngine(tmp_path / "sqlite"), tenant
    from mnemosyne.postgres_engine import PostgresEngine

    return PostgresEngine(_pg_dsn()), tenant


def test_evidence_metadata_many_returns_live_rows_on_every_engine(engine_tenant: tuple[Any, str]) -> None:
    engine, tenant = engine_tenant
    keep = seed_evidence(engine, tenant, "u", "kept row", metadata={"workspace": "/repo/a"})
    gone = seed_evidence(engine, tenant, "u", "erased row", metadata={"workspace": "/repo/b"})
    engine.forget(tenant, gone)
    found = engine.evidence_metadata_many(tenant, [keep, gone, keep, "", "f" * 64])
    assert list(found) == [keep]
    assert found[keep]["workspace"] == "/repo/a"
    assert engine.evidence_metadata_many(tenant, []) == {}


def test_postgres_backfill_rederives_stale_temporal_anchors_per_row() -> None:
    from mnemosyne.postgres_engine import PostgresEngine, _cid_to_bytes, _stable_uuid

    engine = PostgresEngine(_pg_dsn())
    tenant = f"t-sw-es-anchor-{uuid4()}"
    db_tenant = _stable_uuid("tenant", tenant)

    def add(text: str) -> str:
        return seed_evidence(engine, tenant, "u", text, metadata={"source_timezone": "UTC"})

    # Imported on a later day. In Los Angeles this was said on February 29.
    old = seed_evidence(engine, tenant, "u", "Yesterday I adopted a cat named Miso.", metadata={
        "source_timezone": "America/Los_Angeles", "mentioned_at": "2024-03-01T00:30:00+00:00",
    })
    newer = add("Tomorrow I fly to Lisbon.")
    gone = add("Yesterday I lost my keys.")
    engine.forget(tenant, gone)

    def rows() -> dict[str, tuple[Any, int]]:
        with engine.connect() as conn, conn.cursor() as cur:
            engine._set_tenant(cur, db_tenant)
            cur.execute(
                "SELECT encode(cid, 'hex'), temporal_lexeme::text, anchor_version FROM evidence WHERE tenant_id = %s",
                (db_tenant,),
            )
            return {cid: (lex, ver) for cid, lex, ver in cur.fetchall()}

    fresh = rows()
    assert "'28'" in fresh[old][0] and "'2024'" in fresh[old][0] and fresh[old][1] >= 1
    with engine.connect() as conn, conn.cursor() as cur:
        engine._set_tenant(cur, db_tenant)
        # An older release's rows: no stamp, no (or stale) lexeme; a newer release's row is left alone.
        cur.execute("UPDATE evidence SET temporal_lexeme = NULL, anchor_version = 0 WHERE tenant_id = %s AND cid = %s",
                    (db_tenant, _cid_to_bytes(old)))
        cur.execute("UPDATE evidence SET temporal_lexeme = to_tsvector('english', 'custom'), anchor_version = 99 "
                    "WHERE tenant_id = %s AND cid = %s", (db_tenant, _cid_to_bytes(newer)))
        cur.execute("UPDATE evidence SET anchor_version = 0 WHERE tenant_id = %s AND cid = %s",
                    (db_tenant, _cid_to_bytes(gone)))
        cur.execute("SELECT coalesce(max(revision), 0) FROM memory_source_changes WHERE tenant_id = %s", (db_tenant,))
        revision = cur.fetchone()[0]

    assert engine.backfill_temporal_anchors(tenant) == 2
    after = rows()
    assert after[old] == fresh[old]
    assert after[newer] == ("'custom':1", 99)
    assert after[gone][0] is None and after[gone][1] >= 1
    assert engine.backfill_temporal_anchors(tenant) == 0
    with engine.connect() as conn, conn.cursor() as cur:
        engine._set_tenant(cur, db_tenant)
        cur.execute("SELECT coalesce(max(revision), 0) FROM memory_source_changes WHERE tenant_id = %s", (db_tenant,))
        assert cur.fetchone()[0] == revision  # a version bump is not a source change


def test_postgres_backfill_resumes_after_busy_and_read_only_passes() -> None:
    from mnemosyne.postgres_engine import PostgresEngine, _stable_uuid

    dsn = _pg_dsn()
    from psycopg.conninfo import make_conninfo

    tenant = f"t-reindex-{uuid4()}"
    owner = _stable_uuid("tenant", tenant)
    engine = PostgresEngine(dsn)
    seed_evidence(engine, tenant, "u", "Yesterday I checked the clock.", source_type="learning_tool_result")
    with engine.connect() as conn, conn.cursor() as cur:
        engine._set_tenant(cur, owner)
        cur.execute("UPDATE evidence SET anchor_version=0, temporal_lexeme=to_tsvector('stale') "
                    "WHERE tenant_id=%s", (owner,))
    reader = PostgresEngine(make_conninfo(dsn, options="-c default_transaction_read_only=on"))
    assert reader.backfill_temporal_anchors(tenant) == 0
    with engine.connect() as conn, conn.cursor() as cur:
        engine._set_tenant(cur, owner)
        cur.execute("SELECT cid FROM evidence WHERE tenant_id=%s FOR UPDATE", (owner,))
        assert cur.fetchone()
        worker = PostgresEngine(make_conninfo(dsn, options="-c lock_timeout=1s"))
        assert worker.backfill_temporal_anchors(tenant) == 0
    assert worker.backfill_temporal_anchors(tenant) == 1
    with engine.connect() as conn, conn.cursor() as cur:
        engine._set_tenant(cur, owner)
        cur.execute("SELECT temporal_lexeme FROM evidence WHERE tenant_id=%s", (owner,))
        assert cur.fetchone() == (None,)


def test_postgres_backfill_waits_for_a_trigger_that_ignores_anchor_version() -> None:
    psycopg = pytest.importorskip("psycopg")

    from mnemosyne.postgres_engine import PostgresEngine, _cid_to_bytes, _stable_uuid

    dsn = _pg_dsn()
    engine = PostgresEngine(dsn)
    tenant = f"t-sw-es-oldtrigger-{uuid4()}"
    cid = seed_evidence(engine, tenant, "u", "Yesterday I swam.")
    # Swapping in an older release's trigger is a schema change: it needs the schema owner, not the runtime role.
    with psycopg.connect(os.environ.get("MNEMOSYNE_POSTGRES_ADMIN_DSN") or dsn, autocommit=True) as conn:
        current = conn.execute(
            "SELECT pg_get_functiondef('mnemosyne_record_source_change'::regproc)"
        ).fetchone()[0]
        # Exercise the older behavior even when the ignored columns change representation.
        legacy = current.replace("anchor_version", "legacy_anchor")
        assert legacy != current
        before = engine.mental_model_source_revision(tenant)
        conn.execute(legacy)
        try:
            engine._set_tenant(conn.cursor(), _stable_uuid("tenant", tenant))
            conn.execute("UPDATE evidence SET anchor_version = 0 WHERE cid = %s", (_cid_to_bytes(cid),))
            assert engine.mental_model_source_revision(tenant) > before
            # Stamping would log a source change per row; the backfill waits for sql/schema.sql.
            assert engine.backfill_temporal_anchors(tenant) == 0
            assert conn.execute("SELECT anchor_version FROM evidence WHERE cid = %s",
                                (_cid_to_bytes(cid),)).fetchone()[0] == 0
        finally:
            conn.execute(current)
    assert engine.backfill_temporal_anchors(tenant) == 1


def test_postgres_schema_gate_lets_a_role_without_meta_grant_connect() -> None:
    psycopg = pytest.importorskip("psycopg")

    from mnemosyne.postgres_engine import _check_schema_version

    dsn = os.environ.get("MNEMOSYNE_POSTGRES_ADMIN_DSN") or _pg_dsn()
    role = f"sw_es_no_meta_grant_{uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        if not conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]:
            pytest.skip("needs a superuser DSN to create a role")
        conn.execute(f"CREATE ROLE {role} NOLOGIN")
    try:
        with psycopg.connect(dsn) as conn:
            conn.execute(f"SET ROLE {role}")
            _check_schema_version(conn)  # permission denied on mnemosyne_meta: not a refusal
            assert conn.execute("SELECT 1").fetchone() == (1,)
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(f"DROP ROLE IF EXISTS {role}")


def test_postgres_refuses_a_store_stamped_by_a_newer_release() -> None:
    psycopg = pytest.importorskip("psycopg")

    from mnemosyne.postgres_engine import POSTGRES_SCHEMA_VERSION, PostgresEngine

    dsn = _pg_dsn()
    tenant = f"t-sw-es-gate-{uuid4()}"
    PostgresEngine(dsn).append_evidence(
        Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat", content="gate row")
    )

    def stamp(value: str | None) -> None:
        with psycopg.connect(dsn) as conn:
            if value is None:
                conn.execute("DELETE FROM mnemosyne_meta WHERE key = 'schema_version'")
            else:
                conn.execute(
                    "INSERT INTO mnemosyne_meta VALUES ('schema_version', %s) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (value,),
                )

    def stamped() -> str | None:
        with psycopg.connect(dsn) as conn:
            row = conn.execute("SELECT value FROM mnemosyne_meta WHERE key = 'schema_version'").fetchone()
            return None if row is None else row[0]

    try:
        stamp(None)
        PostgresEngine(dsn).get_evidence(tenant, "0" * 64)
        assert stamped() == str(POSTGRES_SCHEMA_VERSION)  # an unstamped store is stamped upward
        for newer in (str(POSTGRES_SCHEMA_VERSION + 1), "garbage"):
            stamp(newer)
            engine = PostgresEngine(dsn)
            with pytest.raises(RuntimeError, match="newer Mnemosyne"):
                seed_evidence(engine, tenant, "u", "refused")
            assert stamped() == newer  # never written downward
    finally:
        stamp(str(POSTGRES_SCHEMA_VERSION))


def test_knowledge_page_paths_are_unique_per_owner(engine_tenant: tuple[Any, str]) -> None:
    from mnemosyne.knowledge_pages import KnowledgePage, KnowledgePageConflict

    engine, tenant = engine_tenant
    if hasattr(engine, "ensure_tenant_and_branch"):
        engine.ensure_tenant_and_branch(tenant)

    def page(user: str, text: str) -> KnowledgePage:
        return KnowledgePage(tenant_id=tenant, user_id=user, path="people/me", title=text, content_markdown=text)

    alice = engine.knowledge_page_create(page("alice", "Alice page"))
    bob = engine.knowledge_page_create(page("bob", "Bob page"))  # no longer a tenant-wide conflict
    with pytest.raises(KnowledgePageConflict):
        engine.knowledge_page_create(page("alice", "Alice again"))
    for user, pid in (("alice", alice), ("bob", bob)):
        assert engine.knowledge_page_get(tenant, path="people/me", user_id=user).page_id == pid
        assert engine.knowledge_page_refresh(tenant, path="people/me", user_id=user).page_id == pid
        assert f"{user.title()} page" in engine.knowledge_page_render_markdown(tenant, path="people/me", user_id=user)
    # A caller without a page of their own sees only the tenant-shared one.
    assert engine.knowledge_page_get(tenant, path="people/me", user_id="carol") is None
    shared = engine.knowledge_page_create(page("", "Shared page"))
    assert engine.knowledge_page_get(tenant, path="people/me", user_id="carol").page_id == shared
    assert engine.knowledge_page_get(tenant, path="people/me", user_id="bob").page_id == bob
    assert engine.knowledge_page_archive(tenant, path="people/me", user_id="bob")
    assert engine.knowledge_page_get(tenant, page_id=bob).status == "archived"
    assert engine.knowledge_page_get(tenant, page_id=alice).status == "active"
    assert engine.knowledge_page_get(tenant, path="people/me", user_id="bob").page_id == shared


def test_sqlite_store_with_tenant_wide_page_path_index_migrates(tmp_path: Path) -> None:
    engine = SqliteEngine(tmp_path / "sqlite")
    tenant = "t-sw-es-kp-migrate"
    engine.list_branches(tenant)
    conn = engine._connect(tenant)
    conn.execute("DROP INDEX knowledge_pages_tenant_branch_user_path_idx")
    conn.execute(
        "CREATE UNIQUE INDEX knowledge_pages_tenant_branch_path_idx ON knowledge_pages(tenant_id, branch, path) "
        "WHERE status != 'retired' AND status != 'archived'"
    )
    conn.execute("DELETE FROM meta WHERE key = 'schema_fast_stamp'")
    conn.commit()
    reopened = SqliteEngine(tmp_path / "sqlite")
    names = {row[0] for row in reopened._connect(tenant).execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "knowledge_pages_tenant_branch_user_path_idx" in names
    assert "knowledge_pages_tenant_branch_path_idx" not in names


def test_postgres_store_with_tenant_wide_page_path_index_migrates() -> None:
    psycopg = pytest.importorskip("psycopg")

    from mnemosyne.postgres_engine import PostgresEngine

    dsn = _pg_dsn()
    with psycopg.connect(dsn) as conn:
        conn.execute("DROP INDEX IF EXISTS knowledge_pages_tenant_branch_user_path_unique")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS knowledge_pages_tenant_branch_path_unique "
            # Old index name; the predicate keeps rows other tests left in this database out of it.
            "ON knowledge_pages (tenant_id, branch, path) WHERE status != 'retired' AND path = 'never/used'"
        )
    PostgresEngine(dsn).knowledge_page_list(f"t-sw-es-kp-{uuid4()}")
    with psycopg.connect(dsn) as conn:
        found = {
            row[0]
            for row in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'knowledge_pages'"
            ).fetchall()
        }
    assert "knowledge_pages_tenant_branch_user_path_unique" in found
    assert "knowledge_pages_tenant_branch_path_unique" not in found


class _CountingProvider:
    """A non-hashing provider that records which texts reach which entry point."""

    name = "counting"

    def __init__(self, dims: int) -> None:
        self.dims = dims
        self.embedded: list[str] = []
        self.batches: list[list[str]] = []
        self.sensitive: list[str] = []

    def _vec(self, text: str) -> list[float]:
        from mnemosyne.text import hashing_embedding

        return hashing_embedding(text, dims=self.dims)

    def embed(self, text: str) -> list[float]:
        self.embedded.append(text)
        return self._vec(text)

    def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.batches.append(list(texts))
        return [self._vec(text) for text in texts]

    def embed_sensitive(self, text: str) -> list[float]:
        self.sensitive.append(text)
        return self._vec(text)


def test_on_read_embedding_is_one_batch_and_private_text_bypasses_shared_caches(
    engine_tenant: tuple[Any, str], tmp_path: Path
) -> None:
    from mnemosyne.retrieval import RetrievalAdapters

    engine, tenant = engine_tenant
    provider = _CountingProvider(dims=1024 if type(engine).__name__ == "PostgresEngine" else 16)
    engine.adapters = RetrievalAdapters(embedding=provider)
    public = [f"public garden note number {i} about tomatoes" for i in range(6)]
    private = "private garden diary about tomatoes"
    for text in public:
        engine.append_evidence(Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat", content=text))
    seed_evidence(engine, tenant, "u", private, sensitivity=2)
    provider.embedded.clear()
    filt = {"tenant_id": tenant, "user_id": "u", "principal": "u", "role": "agent"}
    hits = engine.vector_search("tomatoes garden", 10, filt)
    assert private not in provider.embedded and all(private not in batch for batch in provider.batches)
    assert provider.sensitive.count(private) == 1
    assert any(hit.text == private for hit in hits)
    # Every on-read miss went out in one batch; the only plain embed is the query.
    assert len(provider.batches) <= 1
    assert all(text not in provider.embedded for text in public)


def test_branch_indexed_store_bulk_copy_equals_item_by_item_rebuild(monkeypatch) -> None:
    from mnemosyne.branch_index import BranchIndexedStore, assertion_group_key
    from mnemosyne.cid_lists import evidence_tracked
    from mnemosyne.models import Assertion

    rows = [
        Assertion(tenant_id=t, subject="user", predicate=p, object=f"o{i}", user_id="u", branch=b)
        for i, (t, b, p) in enumerate(
            [("t1", "main", "likes"), ("t2", "main", "lives_in"), ("t1", "c1", "likes"), ("t1", "main", "residence")]
        )
    ]
    store = BranchIndexedStore({f"k{i}": row for i, row in enumerate(rows)}, kind="assertion")
    branch = store.in_branch("t1", "main")
    clone, rebuilt = store.copy(), BranchIndexedStore(store, kind="assertion")

    def views(s):
        return [list(view.items()) for view in (
            s, s.in_branch("t1", "main"), s.in_any_branch("main"), s.of_tenant("t1"),
            s.peers("t1", "main", "user", assertion_group_key("likes")),
        )]

    assert views(clone) == views(rebuilt) == views(store)
    clone.pop("k0")
    store.pop("k3")
    assert list(branch) == ["k0"] and list(clone.in_branch("t1", "main")) == ["k3"]
    assert list(clone.of_tenant("t1")) == ["k2", "k3"]
    assert list(rebuilt.in_any_branch("main")) == ["k0", "k1", "k3"]
    assert not clone.peers("t1", "main", "user", assertion_group_key("likes"))
    assert list(store.peers("t1", "main", "user", assertion_group_key("likes"))) == ["k0"]
    ev = Evidence(tenant_id="t1", user_id="u", actor="user", source_type="chat", content="x")
    evidence = BranchIndexedStore({"e": ev}, kind="evidence")
    with monkeypatch.context() as check:
        check.setattr("mnemosyne.branch_index.track_evidence", lambda _: pytest.fail("re-registered a shared row"))
        sibling = evidence.copy()
        nested = sibling.copy()
    sibling.clear()
    evidence.pop("e")
    assert evidence_tracked(nested["e"])
    replacement = Evidence("t1", "u", "user", "chat", "y")
    nested["e"] = replacement
    assert evidence_tracked(replacement) and not evidence_tracked(ev)
    nested.clear()
    assert not evidence_tracked(replacement)


def test_sqlite_embedding_backfill_keeps_templates_and_rebuilds_only_packed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import struct
    from dataclasses import replace

    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.retrieval import HashingEmbeddingProvider
    from mnemosyne.text import hashing_embedding

    if os.environ.get("MNEMOSYNE_CANDIDATE_MEMO") == "0":
        pytest.skip("the carry needs the candidate memo")
    tenant, filt = "t-sw-es-backfill", {"tenant_id": "t-sw-es-backfill", "branch": "main"}

    def open_engine() -> SqliteEngine:
        engine = SqliteEngine(tmp_path / "sqlite")
        engine.adapters = replace(engine.adapters, embedding=HashingEmbeddingProvider(dims=64))
        return engine

    def results(engine: SqliteEngine) -> list[Any]:
        return [
            [(h.id, struct.pack("<d", h.score), h.channel) for h in engine.vector_search("orbit launch window", 8, f)]
            for f in (filt, {**filt, "query_mode": "passages"})
        ]

    engine = open_engine()
    cids = [
        engine.append_evidence(Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat",
                                        content=f"Note {i}: orbit launch window item {i}", access_policy={"tenant": tenant}))
        for i in range(10)
    ]
    results(engine)
    before = engine._scan_oracle(dict(filt))
    scans: list[Any] = []
    real = LocalMemoryEngine._candidate_hits_uncached

    def counting(self: Any, f: Any, **kwargs: Any) -> Any:
        if kwargs.get("evidence_items") is None and kwargs.get("assertion_items") is None:
            scans.append(f)
        return real(self, f, **kwargs)

    monkeypatch.setattr(LocalMemoryEngine, "_candidate_hits_uncached", counting)
    assert engine.set_evidence_embedding(tenant, cids[3], hashing_embedding("orbit launch window", dims=64))
    patched = results(engine)
    after = engine._scan_oracle(dict(filt))
    assert after is not before and scans == []  # templates carried; only the packed buffer rebuilt
    assert patched[0][0][0] == cids[3]
    monkeypatch.setattr(LocalMemoryEngine, "_candidate_hits_uncached", real)
    assert patched == results(open_engine())


def test_sqlite_opt_in_f32_vectors_widen_to_f64_and_keep_the_width_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import array

    from mnemosyne.sqlite_schema import embedding_blob_to_f64_bytes, pack_embedding, unpack_embedding

    vec = [0.1 * i for i in range(1, 9)]
    blob32 = pack_embedding(vec, dtype="f32")
    widened = embedding_blob_to_f64_bytes(blob32)
    assert list(array.array("d", widened)) == unpack_embedding(blob32)
    assert pack_embedding(vec) == embedding_blob_to_f64_bytes(pack_embedding(vec))  # f64 stays the default

    tenant, filt = "t-sw-es-f32", {"tenant_id": "t-sw-es-f32", "branch": "main"}
    default = SqliteEngine(tmp_path / "f64")
    monkeypatch.setenv("MNEMOSYNE_SQLITE_EMBEDDING_DTYPE", "f32")
    engine = SqliteEngine(tmp_path / "f32")
    from dataclasses import replace

    from mnemosyne.retrieval import HashingEmbeddingProvider

    from mnemosyne.text import hashing_embedding

    query = hashing_embedding("sailing", dims=len(vec))
    for e in (default, engine):
        e.adapters = replace(e.adapters, embedding=HashingEmbeddingProvider(dims=len(vec)))
        for i in range(3):
            e.append_evidence(Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat",
                                       content=f"row {i} about sailing",
                                       embedding=[v + 0.1 * i * (j % 3) for j, v in enumerate(query)]))
    blobs = [r[0] for r in engine._connect(tenant).execute("SELECT embedding FROM evidence")]
    assert all(b.startswith(b"MNEMF32\x00") and len(b) == 8 + 4 * len(vec) for b in blobs)
    assert engine.stored_embedding_dims() == len(vec)
    got, want = engine.vector_search("sailing", 3, filt), default.vector_search("sailing", 3, filt)
    assert [h.id for h in got] == [h.id for h in want] and len(got) == 3
    assert all(h.metadata["stored_embedding_used"] for h in got)
    assert all(abs(a.score - b.score) < 1e-6 for a, b in zip(got, want))


def _stored_widths(engine, tenant, widths):
    from mnemosyne.sqlite_schema import pack_embedding

    conn = engine._connect(tenant)
    with conn:
        conn.executemany("""INSERT INTO evidence
            (tenant_id, cid, user_id, actor, source_type, content, created_at, embedding)
            VALUES(?, ?, 'u', 'user', 'chat', 'text', '2026-01-01T00:00:00Z', ?)""",
            ((tenant, str(i), pack_embedding([1.0] * n, dtype=("f16", "f32", "f64")[i % 3]) if n else None)
             for i, n in enumerate(widths)))
    return conn


@contextmanager
def _bounded_steps(conn, limit=15):
    # Count VM work, not wall time. Scanning even one instruction per note exceeds this bound.
    ticks = []
    conn.set_progress_handler(lambda: ticks.append(1), 100)
    try:
        yield
    finally:
        conn.set_progress_handler(None, 0)
    assert len(ticks) < limit


def test_sqlite_repeat_detection_skips_other_sessions_and_malformed_candidates(tmp_path):
    from mnemosyne.experience.runtime import LearningRuntime

    engine = SqliteEngine(tmp_path)
    runtime = LearningRuntime(engine)
    conn = engine._connect("turns")
    with conn:
        conn.executemany("""INSERT INTO evidence
            (tenant_id, cid, user_id, actor, source_type, session_id, content, trust_tier, created_at, metadata)
            VALUES('turns', ?, 'u', 'user', 'learning_turn', ?, 'same', 1, '2026-01-01T00:00:00Z', ?)""",
            ((str(i), str(i), "{}" if i else "{") for i in range(2048)))
    with _bounded_steps(conn):
        assert runtime._find_existing_learning_turn("turns", "u", "0", "user", "same", 1, None) is None
        assert not runtime._repeated_template("turns", "u", "0", "a" * 64)


def test_sqlite_replay_checks_ignore_unrelated_tombstones_but_keep_legacy_blocks(tmp_path):
    from mnemosyne.experience.receipts import source_segment_id
    from mnemosyne.models import Evidence

    engine = SqliteEngine(tmp_path)
    forgotten = "Please retire this sentence from my notes."
    old = engine.append_evidence(Evidence("t", "u", "user", "learning_turn", forgotten))
    assert engine.forget("t", old)["erased"]
    conn = engine._connect("t")
    with conn:
        conn.executemany("""INSERT INTO evidence
            (tenant_id, cid, user_id, actor, source_type, document_segment_id, content, erased, created_at)
            VALUES('t', ?, 'u', 'user', 'learning_turn', ?, '', 1, '2026-01-01T00:00:00Z')""",
            ((str(i), source_segment_id("t", "u", str(i), "user")) for i in range(4096)))
    segment = source_segment_id("t", "u", "new", "user", workspace="/work")
    with _bounded_steps(conn, 35):
        for text in (forgotten, "This one is new."):
            cid = engine.append_evidence(Evidence("t", "u", "user", "learning_turn", text, document_segment_id=segment))
            assert (cid == old) == (text == forgotten)
            assert (engine.get_evidence("t", cid) is None) == (text == forgotten)


def test_sqlite_vector_width_skips_unembedded_history_and_tracks_changes(tmp_path):
    engine = SqliteEngine(tmp_path)
    conn = _stored_widths(engine, "sparse", [2] + [None] * 2048)
    with _bounded_steps(conn):
        assert engine.stored_embedding_dims() == 2
    with conn:
        conn.execute("""UPDATE evidence SET metadata='{"media_embedding":true}' WHERE embedding IS NOT NULL""")
    assert engine.stored_embedding_dims() is None


def test_sqlite_vector_width_uses_the_last_256_text_vectors_per_file(tmp_path):
    engine = SqliteEngine(tmp_path)
    _stored_widths(engine, "a", [5] * 400 + [3] * 256)
    assert engine.stored_embedding_dims() == 3
    other = _stored_widths(engine, "b", [4] * 600)
    _stored_widths(engine, "c", [3])
    assert engine.stored_embedding_dims() == 3  # 257 votes to 256, regardless of the older rows.
    _stored_widths(engine, "d", [4, 4])
    assert engine.stored_embedding_dims() == 4
    other.execute("DROP INDEX IF EXISTS evidence_text_width")  # A file still awaiting upgrade.
    assert engine.stored_embedding_dims() == 4


def test_sqlite_packed_buffer_owns_the_vectors_and_results_stay_identical(tmp_path: Path) -> None:
    import struct
    from dataclasses import replace

    from mnemosyne.retrieval import HashingEmbeddingProvider
    from mnemosyne import text as text_kernels
    from mnemosyne.text import hashing_embedding

    if text_kernels.NATIVE is None:
        pytest.skip("the packed buffer is the native scan's")
    if os.environ.get("MNEMOSYNE_CANDIDATE_MEMO") == "0":
        pytest.skip("no packed cache without the candidate memo")
    tenant, filt = "t-sw-es-share", {"tenant_id": "t-sw-es-share", "branch": "main"}

    def open_engine() -> SqliteEngine:
        engine = SqliteEngine(tmp_path / "sqlite")
        engine.adapters = replace(engine.adapters, embedding=HashingEmbeddingProvider(dims=32), embed_missing_on_read=False)
        return engine

    def sig(engine: SqliteEngine, f: dict[str, Any]) -> list[Any]:
        return [(h.id, struct.pack("<d", h.score)) for h in engine.vector_search("kayak river trip", 6, f)]

    engine = open_engine()
    for i in range(12):
        engine.append_evidence(Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat",
                                        content=f"Kayak river trip day {i}", access_policy={"tenant": tenant},
                                        embedding=hashing_embedding(f"Kayak river trip day {i}", dims=32)))
    first = sig(engine, filt)
    _oracle, raw_blobs = engine._scan_oracle(dict(filt), with_blobs=True)
    owners = {id(blob.obj) for blob in raw_blobs.values() if isinstance(blob, memoryview)}
    assert len(owners) == 1 and all(isinstance(blob, memoryview) for blob in raw_blobs.values())
    session = sig(engine, {**filt, "session_id": "s1"})  # a filter variant shares that buffer
    assert session == first
    engine.retrieve("kayak river trip", tenant)  # writes access marks: a lifecycle patch
    patched = engine._scan_oracle(dict(filt))
    assert patched is not _oracle and patched._candidate_memo  # views compare equal: templates carried
    fresh = open_engine()
    assert sig(fresh, filt) == sig(engine, filt) == first


def test_knowledge_page_reads_by_id_and_list_are_owner_scoped(engine_tenant: tuple[Any, str]) -> None:
    from mnemosyne.knowledge_pages import KnowledgePage

    engine, tenant = engine_tenant
    if hasattr(engine, "ensure_tenant_and_branch"):
        engine.ensure_tenant_and_branch(tenant)

    def page(user: str, path: str) -> str:
        return engine.knowledge_page_create(
            KnowledgePage(tenant_id=tenant, user_id=user, path=path, title=path, content_markdown=path)
        )

    alice, bob, shared = page("alice", "notes/a"), page("bob", "notes/b"), page("", "notes/shared")
    assert engine.knowledge_page_get(tenant, page_id=bob, user_id="alice") is None
    assert engine.knowledge_page_get(tenant, page_id=alice, user_id="alice").page_id == alice
    assert engine.knowledge_page_get(tenant, page_id=shared, user_id="alice").page_id == shared
    assert engine.knowledge_page_get(tenant, page_id=bob).page_id == bob  # no owner: unchanged
    assert engine.knowledge_page_refresh(tenant, page_id=bob, user_id="alice") is None
    with pytest.raises(ValueError, match="not found"):
        engine.knowledge_page_render_markdown(tenant, page_id=bob, user_id="alice")
    assert not engine.knowledge_page_archive(tenant, page_id=bob, user_id="alice")
    # The owner filter runs before the limit, so other owners' pages never take the slots.
    assert [p.page_id for p in engine.knowledge_page_list(tenant, user_id="bob", limit=2)] == [bob, shared]
    assert [p.page_id for p in engine.knowledge_page_list(tenant, user_id="alice", limit=1)] == [alice]
    assert len(engine.knowledge_page_list(tenant)) == 3


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_mcp_knowledge_pages_read_the_callers_own_page_at_a_shared_path(kind: str, tmp_path: Path) -> None:
    from mnemosyne.mcp_tools import MemoryTools

    engine = LocalMemoryEngine() if kind == "local" else SqliteEngine(tmp_path / "sqlite")
    tools = MemoryTools(engine)
    # Bob's page is created first, so an owner-blind path lookup would find his.
    bob = tools.knowledge_page_create("t", "bob", "people/me", "Bob", "Bob page")["page_id"]
    alice = tools.knowledge_page_create("t", "alice", "people/me", "Alice", "Alice page")["page_id"]
    assert tools.knowledge_page_get("t", "alice", path="people/me")["page_id"] == alice
    assert tools.knowledge_page_get("t", "alice", page_id=bob) is None
    assert "Alice page" in tools.knowledge_page_render_markdown("t", "alice", path="people/me")["markdown"]
    assert tools.knowledge_page_refresh("t", "alice", path="people/me")["page_id"] == alice
    assert tools.knowledge_page_refresh("t", "alice", page_id=bob) is None
    with pytest.raises(ValueError, match="not found"):
        tools.knowledge_page_render_markdown("t", "alice", page_id=bob)
    with pytest.raises(ValueError, match="not found"):
        tools.knowledge_page_update("t", "alice", page_id=bob, title="hijack")
    assert tools.knowledge_page_update("t", "alice", path="people/me", title="Mine")["page_id"] == alice
    assert [p["page_id"] for p in tools.knowledge_page_list("t", "alice", limit=1)] == [alice]
    assert engine.knowledge_page_get("t", page_id=bob).title == "Bob"


def test_auto_memory_session_context_lists_only_the_callers_knowledge_pages() -> None:
    from mnemosyne.frameworks import AutoMemorySession
    from mnemosyne.knowledge_pages import KnowledgePage

    engine = LocalMemoryEngine()
    for user in ("alice", "bob"):
        engine.knowledge_page_create(KnowledgePage(
            tenant_id="t", user_id=user, path=f"people/{user}", title=user, content_markdown=f"{user} private notes"))
    session = AutoMemorySession(engine, "t", "alice", session_id="s", auto_consolidate=False)
    context = session.pre_turn_retrieve("private notes")["context_text"]
    assert "alice private notes" in context and "bob private notes" not in context


def test_hierarchical_page_layer_asks_the_engine_for_the_callers_pages_only() -> None:
    from mnemosyne.answering import resolve_hierarchical_evidence

    engine = LocalMemoryEngine()
    seen: list[Any] = []
    real = engine.knowledge_page_list

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("user_id"))
        return real(*args, **kwargs)

    engine.knowledge_page_list = spy  # type: ignore[method-assign]
    resolve_hierarchical_evidence(engine, "deploy window", tenant_id="t", user_id="alice")
    # The owner filter runs in the engine before its limit, not after it.
    assert seen == ["alice"]


def test_search_page_hits_are_owner_scoped(engine_tenant: tuple[Any, str]) -> None:
    from mnemosyne.knowledge_pages import KnowledgePage

    engine, tenant = engine_tenant
    if hasattr(engine, "ensure_tenant_and_branch"):
        engine.ensure_tenant_and_branch(tenant)

    def page(user: str, path: str, text: str) -> str:
        return engine.knowledge_page_create(
            KnowledgePage(tenant_id=tenant, user_id=user, path=path, title="Saffron risotto", content_markdown=text)
        )

    # Source-free pages: no evidence ACL stands between another owner and the text.
    alice = page("alice", "notes/a", "Saffron risotto needs arborio rice.")
    bob = page("bob", "notes/b", "Saffron risotto: Bob's bank PIN hint is the old street name.")
    shared = page("", "notes/shared", "Saffron risotto serves four.")

    def pages(user: str | None) -> set[str]:
        filt = {"tenant_id": tenant, "role": "reader", "include_synthesized": True,
                **({"user_id": user} if user else {})}
        hits = engine.retrieve(query="saffron risotto", tenant_id=tenant, branch="main", filt=filt).hits
        return {hit.id for hit in hits if hit.kind == "knowledge_page"}

    assert pages("alice") == {alice, shared}
    assert pages("bob") == {bob, shared}
    assert pages("carol") == {shared}
    assert bob in pages(None)  # no owner: the unscoped operator read, as knowledge_page_list reads it


@pytest.mark.parametrize("kind", ["local", "sqlite"])
def test_mmr_batches_public_candidates_and_keeps_private_text_out_of_shared_cache(kind, tmp_path):
    from mnemosyne.retrieval import RetrievalAdapters

    engine = LocalMemoryEngine() if kind == "local" else SqliteEngine(tmp_path)
    try:
        public = ["garden tools", "garden plans", "garden soil"]
        for text in public:
            seed_evidence(engine, "t", "u", text)
        private = "garden diary"
        seed_evidence(engine, "t", "u", private, sensitivity=2)
        scope = {"tenant_id": "t", "user_id": "u", "principal": "u", "role": "agent"}
        hits = engine.lexical_search("garden", 5, scope)
        assert {hit.text for hit in hits} == {*public, private}
        provider = _CountingProvider(16)
        engine.adapters = RetrievalAdapters(embedding=provider, reuse_stored_embeddings=False)
        selected = engine._mmr("garden", hits, 3, scope)
        assert len({hit.id for hit in selected}) == 3
        assert provider.sensitive == [private]
        assert provider.embedded == ["garden"]
        assert len(provider.batches) == 1 and sorted(provider.batches[0]) == sorted(public)
    finally:
        engine.close()


@pytest.fixture
def postgres_index():
    from mnemosyne.postgres_engine import PostgresEngine

    engine = PostgresEngine(_pg_dsn())
    try:
        yield engine, f"vector-{uuid4()}"
    finally:
        engine.close()


@pytest.mark.parametrize("method", ["lexical_search", "vector_search"])
def test_postgres_search_reads_citations_once_per_page_and_rechecks_access(postgres_index, method):
    from mnemosyne.postgres_engine import _stable_uuid
    from tests.records import seed_assertion

    engine, tenant = postgres_index
    sources = [seed_evidence(engine, tenant, "u", f"region {n}") for n in range(3)]
    facts = {seed_assertion(engine, tenant, f"orchard {n}", "has", "saplings", user_id="u",
                            status="active", source_evidence_cids=sources) for n in range(9)}
    search = getattr(engine, method)
    scope = {"tenant_id": tenant, "user_id": "u", "principal": "u"}

    with trace_sql(engine, tenant) as queries:
        assert {h.id for h in search("orchard saplings", 20, scope) if h.kind == "assertion"} == facts
    assert sum("FROM evidence" in q and "cid =" in q and "segment_vectors" not in q for q in queries) == 1
    with engine.connect() as conn, conn.cursor() as cur:
        db_tenant = _stable_uuid("tenant", tenant)
        engine._set_tenant(cur, db_tenant)
        cur.execute("UPDATE evidence SET access_policy = jsonb_build_object('restricted', true) "
                    "WHERE tenant_id = %s AND cid = %s", (db_tenant, bytes.fromhex(sources[1])))
    assert not facts.intersection(h.id for h in search("orchard saplings", 20, scope))


def test_postgres_lexical_hits_carry_embedding_restrictions_into_mmr(postgres_index, monkeypatch):
    from mnemosyne.text import _hashing_embedding_cached
    from tests.records import seed_assertion

    monkeypatch.delenv("MNEMOSYNE_PG_MMR_SPACE", raising=False)
    engine, tenant = postgres_index
    private = seed_evidence(engine, tenant, "u", "garden blooms", sensitivity=2)
    blocked = seed_evidence(engine, tenant, "u", "garden tools", access_policy={"embed_ok": False})
    fact = seed_assertion(engine, tenant, "garden", "has", "tools", user_id="u", status="active",
                          source_evidence_cids=[blocked])
    scope = {"tenant_id": tenant, "user_id": "u", "role": "agent"}
    hits = engine.lexical_search("garden", 5, scope)
    assert {h.id: h.metadata.get("embedding_partition") for h in hits} == {
        private: "private", blocked: "none", fact: "none",
    }
    # Neither an opt-out nor its projection may win on a perfect vector match.
    for hit in hits:
        hit.score = 1
    query = "garden tools"
    _hashing_embedding_cached(query, 256)
    before = _hashing_embedding_cached.cache_info().misses
    assert engine._mmr(query, hits, 1, scope)[0].id == private
    assert _hashing_embedding_cached.cache_info().misses == before


def test_postgres_index_records_model_on_automatic_assertions(postgres_index):
    from dataclasses import replace
    from mnemosyne.retrieval import embedding_space_id
    from tests.records import seed_assertion

    engine, tenant = postgres_index
    source = seed_evidence(engine, tenant, "u", "The garden needs water")
    fact = seed_assertion(engine, tenant, "garden", "needs", "water", user_id="u",
                          status="active", source_evidence_cids=[source])
    scope = {"tenant_id": tenant, "user_id": "u"}
    first = engine.adapters.embedding
    assert fact in {h.id for h in engine.vector_search("garden water", 10, scope)}
    engine.adapters = replace(engine.adapters, embedding=replace(first, name="second-model"),
                              embed_missing_on_read=False)
    due = engine.list_unembedded_targets(tenant, space=embedding_space_id(engine.adapters.embedding))
    assert [item["id"] for item in due["assertions"]] == [fact]
    assert not engine.vector_search("garden water", 10, scope)


@pytest.mark.parametrize("reuse", [False, True], ids=["fresh-only", "new-model"])
def test_postgres_vector_search_can_reembed_both_tables_without_reusing_old_space(postgres_index, reuse):
    from dataclasses import replace
    from tests.records import seed_assertion

    engine, tenant = postgres_index
    source = seed_evidence(engine, tenant, "u", "garden calendar")
    fact = seed_assertion(engine, tenant, "garden", "needs", "water", user_id="u",
                          status="active", source_evidence_cids=[source])
    seed_evidence(engine, tenant, "u", "garden blocked", access_policy={"embed_ok": False})
    provider = _CountingProvider(1024)
    if not reuse:
        provider.name = engine.adapters.embedding.name  # valid width and stamp, still forbidden
    scope = {"tenant_id": tenant, "user_id": "u"}
    engine.adapters = replace(engine.adapters, embedding=provider, reuse_stored_embeddings=reuse,
                              embed_missing_on_read=False)
    assert engine.vector_search("garden", 10, scope) == []
    assert not provider.batches and not provider.sensitive
    engine.adapters = replace(engine.adapters, embed_missing_on_read=True)
    hits = engine.vector_search("garden", 10, scope)
    assert {hit.id for hit in hits} == {source, fact}
    assert all(hit.channel == "postgres_dense_fallback" and not hit.metadata["stored_embedding_used"] for hit in hits)
    assert len(provider.batches) == 1 and sorted(provider.batches[0]) == sorted(h.text for h in hits)
    assert not provider.sensitive


def test_postgres_dense_top_k_and_background_exclude_denied_rows(postgres_index):
    from dataclasses import replace

    engine, tenant = postgres_index
    provider = _CountingProvider(1024)
    engine.adapters = replace(engine.adapters, embedding=provider)
    allowed = seed_evidence(engine, tenant, "u", "Orchard saplings")
    for i in range(4):
        seed_evidence(engine, tenant, "u", f"Hidden grove {i}", embedding=provider.embed("orchard"),
                      access_policy={"allow_principals": ["another-user"]})
    scope = {"tenant_id": tenant, "principal": "u", "user_id": "u"}
    hit, = engine.vector_search("orchard", 1, scope)
    assert hit.id == allowed
    assert hit.metadata["dense_bg_rows"] == 1
    assert hit.metadata["dense_bg_median"] == pytest.approx(hit.score)


@pytest.mark.parametrize("field", ["code", "metadata"])
def test_postgres_passages_withhold_metadata_on_redacted_reads(postgres_index, field):
    engine, tenant = postgres_index
    cid = seed_evidence(engine, tenant, "u", "launch code: albatross",
                        metadata={"tags": ["albatross"], "event_start": "2025-01-01"},
                        access_policy={"redact_fields": [field], "min_role_for_raw": "operator"})
    public, = engine.passage_candidates({"tenant_id": tenant, "role": "reader"})
    raw, = engine.passage_candidates({"tenant_id": tenant, "role": "operator"})
    assert public.id == raw.id == cid
    assert "albatross" not in json.dumps(public.to_dict())
    assert "event_start" not in public.metadata
    assert raw.text.endswith("albatross") and raw.metadata["tags"] == ["albatross"]
    assert raw.metadata["event_start"] == "2025-01-01T00:00:00+00:00"


@pytest.mark.parametrize("tenant_policy", [False, True])
def test_postgres_complete_keyword_page_needs_only_one_read_per_table(postgres_index, tenant_policy, monkeypatch):
    from tests.records import seed_assertion

    engine, tenant = postgres_index
    policy = {"tenant": tenant} if tenant_policy else {}
    note = seed_evidence(engine, tenant, "u", "Clean alpha yesterday.", access_policy=policy)
    fact = seed_assertion(engine, tenant, "garden", "tag", "alpha", user_id="u", status="active",
                          source_evidence_cids=[note], access_policy=policy)
    execute = engine._psycopg.Cursor.execute
    pages = []

    def count_pages(cur, sql, params=None, **kwargs):
        if "@@" in sql and ("FROM evidence " in sql or "FROM assertions " in sql):
            pages.append((params[-1], kwargs.get("prepare")))
        return execute(cur, sql, params, **kwargs)

    monkeypatch.setattr(engine._psycopg.Cursor, "execute", count_pages)
    hits = engine.lexical_search("alpha", 3, {"tenant_id": tenant, "role": "reader"})
    assert sorted(h.id for h in hits) == sorted([note, fact])
    assert len(pages) == 2
    assert sorted(limit for limit, _ in pages) == [3, 128]
    assert all(bool(prepare) == engine._prepare_hot_queries for _, prepare in pages)


def test_postgres_preserves_term_expansion_and_refills_blocked_search_pages(postgres_index):
    from tests.records import seed_assertion

    engine, tenant = postgres_index
    scope = {"tenant_id": tenant, "role": "reader"}
    # PostgreSQL parses the path as one lexeme. BM25 can also match the components.
    path = seed_evidence(engine, tenant, "u", "orchard/station")
    parts = seed_evidence(engine, tenant, "u", "orchard station")
    hits = engine.lexical_search("orchard/station", 5, scope)
    assert sorted(h.id for h in hits) == sorted([path, parts])

    # Higher lexical scores fill more than a full page in both source tables.
    denied = {"allow_principals": ["somebody-else"]}
    with engine.source_transaction(tenant):
        for i in range(132):
            seed_evidence(engine, tenant, "u", f"cedar cedar cedar {i}", access_policy=denied)
    note = seed_evidence(engine, tenant, "u", "cedar")
    for i in range(8):
        seed_assertion(engine, tenant, f"parcel {i}", "has", "cedar cedar cedar",
                       access_policy=denied, source_evidence_cids=[note], status="active")
    fact = seed_assertion(engine, tenant, "garden", "has", "cedar", confidence=0.5,
                          source_evidence_cids=[note], status="active")
    hits = engine.lexical_search("cedar", 2, scope)
    assert sorted(h.id for h in hits) == sorted([note, fact])


def test_postgres_keyword_ties_favor_trusted_visible_sources_before_cutoff(postgres_index):
    engine, tenant = postgres_index
    # More than a candidate page and a term refill. Keep the trusted row away
    # from both ends of the CID order so a lucky hash cannot rescue the test.
    rows = sorted((Evidence(tenant, "u", "user", "chat", f"orchard station {i}", trust_tier=2)
                   for i in range(216)), key=Evidence.computed_cid)
    rows[78].trust_tier = 0
    with engine.source_transaction(tenant):
        for row in rows:
            engine.append_evidence(row)
    trusted = rows[78].computed_cid()
    hits = engine.lexical_search("orchard station", 1, {"tenant_id": tenant, "max_trust_tier": 2})
    assert [h.id for h in hits] == [trusted]


def test_postgres_keyword_page_preserves_a_complete_match_among_repeated_words(postgres_index):
    engine, tenant = postgres_index
    with engine.source_transaction(tenant):
        target = seed_evidence(engine, tenant, "u", "orchard convoy")
        # Each term has more distractors than the per-term supplement can hold.
        for i in range(66):
            for word in ("orchard", "convoy"):
                seed_evidence(engine, tenant, "u", f"{(word + ' ') * 20}note {i}")
    hits = engine.lexical_search("orchard convoy", 3, {"tenant_id": tenant})
    assert hits[0].id == target and len(hits) == 3


def test_postgres_dense_equal_scores_break_ties_by_cid_before_limit(postgres_index):
    engine, tenant = postgres_index
    vector = engine.adapters.embedding.embed("orchard")
    rows = [Evidence(tenant, "u", "user", "chat", f"orchard #{i}", embedding=vector) for i in range(9)]
    cids = [engine.append_evidence(e) for e in sorted(rows, key=lambda e: e.computed_cid(), reverse=True)]
    hits = engine.vector_search("orchard", 3, {"tenant_id": tenant})
    assert [hit.id for hit in hits] == sorted(cids)[:3]


def test_postgres_index_honors_missing_vector_read_policy(postgres_index):
    from dataclasses import replace

    engine, tenant = postgres_index
    private = "Private garden notes"
    cid = seed_evidence(engine, tenant, "u", private, sensitivity=2)
    provider = _CountingProvider(1024)
    scope = {"tenant_id": tenant, "user_id": "u", "principal": "u", "role": "agent"}
    engine.adapters = replace(engine.adapters, embedding=provider, embed_missing_on_read=False)
    off = engine.vector_search("garden", 10, scope)
    engine.adapters = replace(engine.adapters, embed_missing_on_read=True)
    on = engine.vector_search("garden", 10, scope)
    assert not off and [hit.id for hit in on] == [cid]
    assert provider.sensitive == [private] and provider.embedded == ["garden", "garden"]


def test_postgres_index_rechecks_older_dependency_policy_before_search_and_backfill(postgres_index):
    from dataclasses import replace
    from mnemosyne.postgres_engine import _stable_uuid
    from tests.records import seed_assertion

    engine, tenant = postgres_index
    root = seed_evidence(engine, tenant, "u", "The garden address")
    derived = seed_evidence(engine, tenant, "u", "The garden road", metadata={"source_evidence_cids": [root]})
    fact = seed_assertion(engine, tenant, "garden", "on", "the road", user_id="u",
                          status="active", source_evidence_cids=[derived])
    scope = {"tenant_id": tenant, "user_id": "u"}
    assert fact in {hit.id for hit in engine.vector_search("garden road", 10, scope)}
    db_tenant = _stable_uuid("tenant", tenant)
    # Reproduce a policy migration that predates transitive partition checks.
    with engine.connect() as conn, conn.cursor() as cur:
        engine._set_tenant(cur, db_tenant)
        cur.execute("UPDATE evidence SET access_policy = access_policy || '{\"embed_ok\": false}'::jsonb "
                    "WHERE tenant_id = %s AND cid = %s", (db_tenant, bytes.fromhex(root)))
        cur.execute("UPDATE evidence SET embedding = NULL WHERE tenant_id = %s AND cid = %s",
                    (db_tenant, bytes.fromhex(derived)))
    stale = engine.vector_search("garden road", 10, scope)
    assert engine.set_assertion_embedding(tenant, fact, None)
    provider = _CountingProvider(1024)
    engine.adapters = replace(engine.adapters, embedding=provider)
    report = engine.vector_backfill_apply(tenant)
    assert not provider.embedded and not provider.batches and not provider.sensitive
    assert not stale and not report["ok"] and report["applied_count"] == 0
    assert {row["row_id"] for row in report["failures"]} == {derived, fact}
    assert "garden" not in str(report)


def test_postgres_index_backfill_does_not_replace_concurrent_vector(postgres_index):
    from dataclasses import replace

    engine, tenant = postgres_index
    cid = seed_evidence(engine, tenant, "u", "Garden study", sensitivity=2)
    plan = engine.vector_backfill_plan(tenant)
    assert plan["total_backlog"] == 1 and [c["row_id"] for c in plan["candidates"]] == [cid]
    assert "Garden study" not in str(plan)
    replacement = [1., 0.] * 512

    class Writer(_CountingProvider):
        def embed_sensitive(self, text):
            if not engine.set_evidence_embedding(tenant, cid, replacement, space="new-model"):
                raise RuntimeError("concurrent write failed")
            return super().embed_sensitive(text)

    engine.adapters = replace(engine.adapters, embedding=Writer(1024))
    report = engine.vector_backfill_apply(tenant)
    assert engine.get_evidence(tenant, cid).embedding == replacement
    assert report["applied_count"] == 0


def test_postgres_vector_backfill_apply_updates_assertions_with_redacted_report(postgres_index):
    from dataclasses import replace
    from hashlib import sha256
    from mnemosyne.retrieval import embedding_space_id
    from tests.records import seed_assertion

    engine, tenant = postgres_index
    aid = seed_assertion(engine, tenant, "alice", "handles", "private-vector",
                         user_id="u", sensitivity=2, scope={"zone": "main"})
    assert engine.set_assertion_embedding(tenant, aid, None)
    provider = _CountingProvider(1024)
    engine.adapters = replace(engine.adapters, embedding=provider)
    report = engine.vector_backfill_apply(tenant, limit=1)
    assert report["ok"] and report["complete"] and report["failed_count"] == 0
    assert report["applied_count"] == 1 and report["redaction"]["raw_content_omitted"]
    assert "alice" not in str(report) and "private-vector" not in str(report)
    assert provider.sensitive == ["alice handles private-vector"] and not provider.embedded
    [row] = report["applied"]
    assert row["table"] == "assertions" and row["row_id"] == aid and row["embedding_partition"] == "private"
    digest = sha256(b"alice\0handles\0private-vector\0{'zone': 'main'}").hexdigest()
    assert row["statement_hash_sha256"] == digest
    assert not engine.list_unembedded_targets(tenant, space=embedding_space_id(provider),
                                              restamp_unstamped=True)["assertions"]
    assert engine.vector_backfill_apply(tenant)["applied_count"] == 0
    assert len(provider.sensitive) == 1


@pytest.mark.parametrize("batch_error", [False, True], ids=["batched", "malformed"])
def test_postgres_backfill_batches_only_public_text_and_preserves_mapping(postgres_index, monkeypatch, batch_error):
    from dataclasses import replace
    from mnemosyne.postgres_engine import _stable_uuid
    from tests.records import seed_assertion

    engine, tenant = postgres_index
    monkeypatch.setenv("MNEMOSYNE_EMBED_BATCH_SIZE", "3")
    public = {seed_evidence(engine, tenant, "u", f"Plant number {i}"): f"Plant number {i}" for i in range(5)}
    private = seed_evidence(engine, tenant, "u", "Private watering plan", sensitivity=2)
    seed_evidence(engine, tenant, "u", "Excluded plant", access_policy={"embed_ok": False})
    facts = {seed_assertion(engine, tenant, f"plot {i}", "has", "soil", user_id="u",
                            source_evidence_cids=[next(iter(public))]): f"plot {i} has soil" for i in range(3)}
    db_tenant = _stable_uuid("tenant", tenant)
    with engine.connect() as conn, conn.cursor() as cur:
        engine._set_tenant(cur, db_tenant)
        cur.execute("UPDATE evidence SET embedding = NULL WHERE tenant_id = %s", (db_tenant,))
        cur.execute("UPDATE assertions SET embedding = NULL WHERE tenant_id = %s", (db_tenant,))

    class Provider(_CountingProvider):
        def embed_many(self, texts):
            vectors = super().embed_many(texts)
            return vectors[1:] if batch_error else vectors

    provider = Provider(1024)
    engine.adapters = replace(engine.adapters, embedding=provider)
    report = engine.vector_backfill_apply(tenant)
    assert report["ok"] and report["complete"] and report["applied_count"] == 9
    assert sorted(len(chunk) for chunk in provider.batches) == [2, 3, 3]
    assert sorted(text for chunk in provider.batches for text in chunk) == sorted([*public.values(), *facts.values()])
    assert provider.sensitive == ["Private watering plan"]
    assert len(provider.embedded) == (8 if batch_error else 0)
    assert "Private watering plan" not in str(report)
    with engine.connect() as conn, conn.cursor() as cur:
        engine._set_tenant(cur, db_tenant)
        cur.execute("""
            SELECT encode(cid,'hex'), embedding::text FROM evidence WHERE tenant_id = %s AND embedding IS NOT NULL
            UNION ALL SELECT id::text, embedding::text FROM assertions WHERE tenant_id = %s
        """, (db_tenant, db_tenant))
        saved = dict(cur.fetchall())
    expected = {**public, **facts, private: "Private watering plan"}
    assert saved.keys() == expected.keys()
    for key, text in expected.items():
        assert json.loads(saved[key]) == pytest.approx(provider._vec(text))


def test_knowledge_page_list_fills_limit_after_custody_and_normalizes_prefix(engine_tenant):
    from mnemosyne.knowledge_pages import KnowledgePage

    engine, tenant = engine_tenant
    retired = seed_evidence(engine, tenant, "alice", "withdrawn note")
    pages = {}
    for path in ("a", "k-a/first", "k_a/stale", "k_a/useful"):
        cids = [retired] if path.endswith("stale") else []
        pages[path] = engine.knowledge_page_create(KnowledgePage(
            tenant, path, path, path, user_id="alice", source_evidence_cids=cids, tags=["work"],
        ))
    assert engine.retire_evidence(tenant, retired)
    for prefix in ("k_a", "K_A", " k_a/ "):
        result = engine.knowledge_page_list(tenant, folder=prefix, user_id="alice", tags=["work"], limit=1)
        assert [p.page_id for p in result] == [pages["k_a/useful"]]
    assert engine.knowledge_page_list(tenant, tags=["work"], limit=0) == []


def test_observation_limit_fills_past_retirement_and_persists_retraction(engine_tenant):
    from datetime import UTC, datetime, timedelta
    from mnemosyne.observations import Observation

    engine, tenant = engine_tenant
    alive, old = [seed_evidence(engine, tenant, "alice", note) for note in ("current", "withdrawn")]
    saved = []
    for index, cid in enumerate((alive, old, old)):
        saved.append(engine.observation_upsert(Observation(
            tenant, "alice", "work", f"tag{index}", f"claim {index}", source_evidence_cids=[cid],
            created_at=datetime(2025, 1, 1, tzinfo=UTC) + timedelta(seconds=index),
        )))
    assert engine.retire_evidence(tenant, old)
    expired = engine.observation_get(tenant, saved[2])
    assert expired.status == "retracted" and isinstance(expired.updated_at, datetime)
    result = engine.observation_list(tenant, subject="work", user_id="alice", limit=1)
    assert [o.observation_id for o in result] == saved[:1]
    assert engine.observation_get(tenant, saved[1], validate_custody=False).status == "retracted"


def test_listed_custody_batches_live_sources_and_keeps_stored_policy_private(engine_tenant):
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.observations import Observation

    engine, tenant = engine_tenant
    refs = [seed_evidence(engine, tenant, "alice", f"note {i}") for i in range(8)]
    for i, cid in enumerate(refs):
        engine.observation_upsert(Observation(
            tenant, "alice", "work", f"tag{i}", f"claim {i}", source_evidence_cids=[cid],
            access_policy={"allow_roles": ["operator"]},
        ))
        engine.knowledge_page_create(KnowledgePage(
            tenant, f"k/{i}", f"Note {i}", f"body {i}", user_id="alice", source_evidence_cids=[cid],
            access_policy={"allow_roles": ["operator"]},
        ))
    for read in (engine.observation_list, engine.knowledge_page_list):
        with trace_sql(engine, tenant) as queries:
            rows = read(tenant, user_id="alice")
        assert sorted(row.source_evidence_cids[0] for row in rows) == sorted(refs)
        for row in rows:
            row.access_policy["allow_roles"].clear()
            row.source_evidence_cids.clear()
        again = read(tenant, user_id="alice")
        assert len(again) == len(refs)
        assert all(row.access_policy == {"allow_roles": ["operator"]} and row.source_evidence_cids for row in again)
        reads = [q for q in queries if any(f"from {table} " in " ".join(q.lower().split())
                                         for table in ("evidence", "observations", "knowledge_pages"))]
        assert len(reads) <= 3, "reading eight grounded records must not need one lookup per source"


def test_imported_observation_order_uses_the_supplied_clock_and_an_id_tie_break(engine_tenant):
    from datetime import UTC, datetime, timedelta
    from mnemosyne.observations import Observation

    engine, tenant = engine_tenant
    base = datetime(2025, 5, 5, tzinfo=UTC)
    for name, offset in (("b", 1), ("c", 1), ("a", 0)):
        when = base + timedelta(microseconds=offset)
        engine.observation_upsert(Observation(tenant, "u", "s", name, name, observation_id=name,
                                              created_at=when, updated_at=when))
    ordered = engine.observation_list(tenant)
    assert [o.observation_id for o in ordered] == ["c", "b", "a"]
    assert ordered[-1].created_at == ordered[-1].updated_at == base


def test_observation_compare_and_set_allows_one_writer_and_preserves_creation(engine_tenant):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from mnemosyne.observations import Observation, ObservationConflict

    engine, tenant = engine_tenant
    key = engine.observation_upsert(Observation(tenant, "u", "work", "project", "original"))
    original = engine.observation_get(tenant, key)
    barrier = threading.Barrier(2)

    def edit(text):
        record = {**original.to_dict(), "content": text, "version": 42, "created_at": "2020-12-01T00:00:00Z"}
        barrier.wait(timeout=5)
        try:
            return engine.save_observation_record(tenant, key, record, expected_version=original.version)
        except ObservationConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(edit, ("first", "second")))
    assert results.count(None) == 1
    stored = engine.observation_get(tenant, key)
    assert stored.content in {"first", "second"} and stored.version == original.version + 1
    assert stored.created_at == original.created_at
    assert stored.to_dict() in results


@contextmanager
def _failed_receipt(engine, monkeypatch):
    action = ("_persist" if isinstance(engine, LocalMemoryEngine) else
              "_audit_row" if isinstance(engine, SqliteEngine) else "_audit")

    def refuse(*args, **kwargs):
        raise OSError("receipt failed")

    with monkeypatch.context() as patch:
        patch.setattr(engine, action, refuse)
        with pytest.raises(OSError, match="receipt failed"):
            yield


def test_observation_failure_does_not_leave_a_partial_replacement(engine_tenant, monkeypatch):
    from mnemosyne.observations import Observation

    engine, tenant = engine_tenant
    key = engine.observation_upsert(Observation(tenant, "u", "work", "project", "original"))
    row = engine.observation_get(tenant, key)
    before = row.to_dict()
    row.content = "aborted"
    with _failed_receipt(engine, monkeypatch):
        engine.observation_upsert(row)
    assert engine.observation_get(tenant, key).to_dict() == before


def test_reconciliation_rejects_a_different_tenant_before_writing(engine_tenant):
    from mnemosyne.observations import Observation

    engine, tenant = engine_tenant
    with pytest.raises(ValueError, match="tenant"):
        engine.observation_reconcile(tenant, observation=Observation(tenant + "-other", "u", "s", "t", "wrong owner"))
    assert engine.observation_list(tenant) == []


def test_observation_quotes_and_standing_share_one_batch_of_live_sources(engine_tenant):
    from mnemosyne.observations import Observation, ProofQuoteValidationError

    engine, tenant = engine_tenant
    cids = [seed_evidence(engine, tenant, "alice", f"note {i}", source_identity=f"origin-{i}") for i in range(8)]
    obs = Observation(tenant, "alice", "work", "project", "combined", source_evidence_cids=cids,
                      proof_quotes=[{"cid": cid, "quote": f"note {i}"} for i, cid in enumerate(cids)])
    with trace_sql(engine, tenant) as queries:
        key = engine.observation_upsert(obs)
    saved = engine.observation_get(tenant, key)
    assert saved.independent_source_count == 8 and saved.standing > 0.51
    assert [q.quote for q in saved.proof_quotes] == [f"note {i}" for i in range(8)]
    obs.proof_quotes[3].quote = "not in that note"
    with pytest.raises(ProofQuoteValidationError):
        engine.observation_upsert(obs)
    assert engine.observation_get(tenant, key).to_dict() == saved.to_dict()
    reads = sql_reads(queries, "evidence")
    assert len(reads) <= 1, "quotes, tombstones and independent-source counts need the same evidence"


def test_sql_lists_leave_unused_embedding_columns_in_storage(engine_tenant, monkeypatch):
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.observations import Observation

    engine, tenant = engine_tenant
    obs = engine.observation_upsert(Observation(tenant, "alice", "work", "project", "summary"))
    page = engine.knowledge_page_create(KnowledgePage(tenant, "work/plan", "Work", "body"))
    assert engine.set_observation_embedding(tenant, obs, [1.0] * 1024, space="projection")
    assert engine.set_knowledge_page_embedding(tenant, page, [0.5] * 1024, space="projection")
    columns = set()
    if isinstance(engine, SqliteEngine):
        import sqlite3

        def record(action, table, column, *_):
            if action == sqlite3.SQLITE_READ and table == "observations":
                columns.add(column)
            return sqlite3.SQLITE_OK

        conn = engine._connect(tenant)
        conn.set_authorizer(record)
    elif not isinstance(engine, LocalMemoryEngine):
        execute = engine._psycopg.Cursor.execute

        def trace(cursor, *args, **kwargs):
            result = execute(cursor, *args, **kwargs)
            names = {col.name for col in (cursor.description or ())}
            if names & {"observation_id", "page_id"}:
                columns.update(names)
            return result

        monkeypatch.setattr(engine._psycopg.Cursor, "execute", trace)
    try:
        assert [o.content for o in engine.observation_list(tenant)] == ["summary"]
        assert [p.title for p in engine.knowledge_page_list(tenant)] == ["Work"]
    finally:
        if isinstance(engine, SqliteEngine):
            conn.set_authorizer(None)
    if not isinstance(engine, LocalMemoryEngine):
        assert "content" in columns and "embedding" not in columns
    assert not engine.set_observation_embedding(tenant, obs, [0.0] * 1024, space="projection", only_if_missing=True)


def test_sqlite_lists_seek_the_next_live_row_in_chronological_order(tmp_path):
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.observations import Observation

    engine = SqliteEngine(tmp_path)
    tenant = "seek"
    live, stale = (seed_evidence(engine, tenant, "u", note) for note in ("live", "stale"))
    conn = engine._connect(tenant)
    for i, stamp in enumerate(("2026-01-01T00:00:00.999998Z", "2025-12-31T20:00:00.999999-04:00",
                               "2026-01-01T01:00:01+01:00", "2026-01-01T00:00:01.1Z")):
        cid = stale if i == 3 else live
        key = engine.observation_upsert(Observation(tenant, "u", "s", str(i), str(i), source_evidence_cids=[cid]))
        conn.execute("UPDATE observations SET created_at = ? WHERE observation_id = ?", (stamp, key))
        conn.commit()
    engine.knowledge_page_create(KnowledgePage(tenant, "plan", "Plan", "body"))
    assert engine.retire_evidence(tenant, stale)
    with trace_sql(engine, tenant) as queries:
        assert [o.content for o in engine.observation_list(tenant, limit=2)] == ["2", "1"]
        assert [p.path for p in engine.knowledge_page_list(tenant, limit=1)] == ["plan"]
    windows = [q for q in queries if "ORDER BY" in q and ("FROM observations " in q or "FROM knowledge_pages " in q)]
    assert len(windows) == 3
    for sql in windows:
        plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
        assert not any("TEMP B-TREE" in step for step in plan), plan


def test_empty_observation_history_and_proofs_are_detached_on_read():
    from mnemosyne.observations import Observation

    engine = LocalMemoryEngine()
    key = engine.observation_upsert(Observation("t", "u", "s", "tag", "note"))
    saved = engine.observation_get("t", key).to_dict()
    listed, = engine.observation_list("t")
    listed.proof_quotes.append({"cid": "a" * 64, "quote": "invented"})
    listed.contradiction_history.append({"content": "edited"})
    assert engine.observation_get("t", key, validate_custody=False).to_dict() == saved


def test_edited_page_path_and_folder_agree_on_exact_segment_boundaries(engine_tenant):
    from mnemosyne.knowledge_pages import KnowledgePage

    engine, tenant = engine_tenant
    for path in ("a-b", "a-b/c", "a/one", "a0", "aa", "b"):
        engine.knowledge_page_create(KnowledgePage(tenant, path, path, "other"))
    page = KnowledgePage(tenant, "draft", "Root", "body")
    page.path = " A "
    key = engine.knowledge_page_create(page)
    assert engine.knowledge_page_get(tenant, path="a").page_id == key
    assert [p.path for p in engine.knowledge_page_list(tenant, folder="a")] == ["a", "a/one"]
    assert [p.path for p in engine.knowledge_page_list(tenant, folder="a/")] == ["a/one"]
    page.path = " A/NEW "
    assert engine.knowledge_page_update(page).path == "a/new"
    assert [p.path for p in engine.knowledge_page_list(tenant, folder="a")] == ["a/new", "a/one"]


def test_page_archive_uses_resolved_branch_and_scrubs_its_vector(engine_tenant):
    from mnemosyne.knowledge_pages import KnowledgePage

    engine, tenant = engine_tenant
    engine.branch("draft", tenant_id=tenant)
    key = engine.knowledge_page_create(KnowledgePage(tenant, "topic", "Draft", "draft"), branch="draft")
    main = KnowledgePage(tenant, "topic", "Main", "main", page_id=key)
    engine.knowledge_page_create(main)
    for branch in ("main", "draft"):
        assert engine.set_knowledge_page_embedding(tenant, key, [0.5] * 1024, branch=branch, space="draft-v1")
    assert engine.knowledge_page_archive(tenant, "draft", page_id=key)
    archived = engine.knowledge_page_get(tenant, "draft", page_id=key)
    assert (archived.status, archived.version) == ("archived", 2)
    assert not archived.maintenance.get("embedding") and "embedding_space" not in archived.maintenance
    untouched = engine.knowledge_page_get(tenant, key)
    assert (untouched.status, untouched.version, untouched.title) == ("active", 1, "Main")
    assert not engine.set_knowledge_page_embedding(tenant, key, [0.7] * 1024, space="draft-v1", only_if_missing=True)


def test_page_snapshot_preserves_imported_clock_and_matches_updated_state(engine_tenant):
    from datetime import UTC, datetime
    from mnemosyne.knowledge_pages import KnowledgePage

    engine, tenant = engine_tenant
    original = datetime(2024, 10, 4, tzinfo=UTC)
    page = KnowledgePage(tenant, "topics/a", "Alpha", "v1", created_at=original, updated_at=original)
    key = engine.knowledge_page_create(page)
    saved = engine.knowledge_page_get(tenant, key)
    assert saved.created_at == saved.updated_at == original
    assert engine.set_knowledge_page_embedding(tenant, key, [0.5] * 1024, space="page-v1")
    edit = engine.knowledge_page_get(tenant, key)
    edit.created_at = datetime(2025, 12, 2, tzinfo=UTC)
    edit.title = "Beta"
    updated = engine.knowledge_page_update(edit, expected_version=1)
    assert updated.created_at == original and updated.updated_at > original
    assert not updated.maintenance.get("embedding") and "embedding_space" not in updated.maintenance
    assert updated.to_dict() == engine.knowledge_page_get(tenant, key).to_dict()
    assert engine.set_knowledge_page_embedding(tenant, key, [0.25] * 1024, space="page-v1", only_if_missing=True)


def test_page_metadata_keeps_same_vector_but_owner_change_requires_revalidation(engine_tenant):
    from mnemosyne.knowledge_pages import KnowledgePage

    engine, tenant = engine_tenant
    key = engine.knowledge_page_create(KnowledgePage(tenant, "topic", "Alpha", "v1", user_id="alice"))
    assert engine.set_knowledge_page_embedding(tenant, key, [0.5] * 1024, space="page-v1")
    page = engine.knowledge_page_get(tenant, key)
    page.tags = ["new"]
    engine.knowledge_page_update(page)
    assert not engine.set_knowledge_page_embedding(tenant, key, [0.25] * 1024, space="page-v1", only_if_missing=True)
    page.user_id = "bob"
    engine.knowledge_page_update(page)
    assert engine.knowledge_page_get(tenant, key, user_id="alice") is None
    assert engine.set_knowledge_page_embedding(tenant, key, [0.75] * 1024, space="page-v1", only_if_missing=True)


def test_page_failure_does_not_leave_a_partial_replacement(engine_tenant, monkeypatch):
    from mnemosyne.knowledge_pages import KnowledgePage

    engine, tenant = engine_tenant
    key = engine.knowledge_page_create(KnowledgePage(tenant, "topic", "Alpha", "v1"))
    assert engine.set_knowledge_page_embedding(tenant, key, [0.5] * 1024, space="page-v1")
    page = engine.knowledge_page_get(tenant, key)
    before = page.to_dict()
    page.content_markdown = "aborted"
    with _failed_receipt(engine, monkeypatch):
        engine.knowledge_page_update(page)
    assert engine.knowledge_page_get(tenant, key).to_dict() == before
    assert not engine.set_knowledge_page_embedding(tenant, key, [0.25] * 1024, space="page-v1", only_if_missing=True)


def test_page_transitive_custody_batches_sources_and_keeps_an_archive_closed(engine_tenant):
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.observations import Observation
    from tests.records import seed_assertion

    engine, tenant = engine_tenant
    refs = [seed_evidence(engine, tenant, "u", f"proof {n}") for n in range(16)]
    obs = [engine.observation_upsert(Observation(tenant, "u", "work", str(i), f"obs {i}",
                                                proof_quotes=[{"cid": cid, "quote": f"proof {i}"}]))
           for i, cid in enumerate(refs[:8])]
    facts = [seed_assertion(engine, tenant, "u", f"fact_{i}", "value", source_evidence_cids=[cid])
             for i, cid in enumerate(refs[8:])]
    with trace_sql(engine, tenant) as inserts:
        key = engine.knowledge_page_create(KnowledgePage(
            tenant, "topic", "Alpha", "notes", source_observation_ids=obs, source_assertion_ids=facts,
        ))
    with trace_sql(engine, tenant) as reads:
        assert engine.knowledge_page_get(tenant, key).status == "active"
    assert engine.knowledge_page_archive(tenant, key)
    assert engine.retire_evidence(tenant, refs[2])
    assert engine.knowledge_page_get(tenant, key).status == "archived"
    assert engine.knowledge_page_get(tenant, path="topic") is None
    for queries in (inserts, reads):
        statements = [" ".join(q.lower().split()) for q in queries]
        for table in ("evidence", "observations", "assertions"):
            assert sum(f"from {table} " in q for q in statements) <= 1, table


@pytest.mark.parametrize("reuse", ["1", "0"], ids=["pooled", "fresh"])
def test_knowledge_page_create_and_update_inside_mental_model_guard_avoid_exclusive_lock_and_ddl(monkeypatch, reuse):
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.postgres_engine import PostgresEngine

    monkeypatch.setenv("MNEMOSYNE_PG_CONN_REUSE", reuse)
    tenant = f"page-guard-{uuid4()}"
    with PostgresEngine(_pg_dsn()) as engine:
        cid = seed_evidence(engine, tenant, "u", "launch details")
        page = KnowledgePage(tenant, "docs/launch", "Launch", "details", user_id="u", source_evidence_cids=[cid])
        with trace_sql(engine, tenant) as queries:
            with pytest.raises(RuntimeError, match="cancel publication"):
                with engine.mental_model_guard(tenant):
                    key = engine.knowledge_page_create(page)
                    page.title = "Launch v2"
                    assert engine.knowledge_page_update(page, expected_version=1).version == 2
                    saved = engine.knowledge_page_get(tenant, key)
                    assert (saved.title, saved.version, saved.status) == ("Launch v2", 2, "active")
                    assert engine.knowledge_page_archive(tenant, key)
                    assert engine.knowledge_page_get(tenant, key).status == "archived"
                    raise RuntimeError("cancel publication")
        assert engine.knowledge_page_get(tenant, key) is None
        assert any("pg_advisory_xact_lock_shared(" in q for q in queries)
        assert not any("pg_advisory_xact_lock(" in q or q.strip().startswith(
            ("INSERT INTO tenants", "INSERT INTO branches", "CREATE ", "ALTER TABLE")
        ) for q in queries)


def test_sqlite_page_archive_rolls_back_with_publication(tmp_path):
    from mnemosyne.knowledge_pages import KnowledgePage

    engine = SqliteEngine(tmp_path)
    key = engine.knowledge_page_create(KnowledgePage("tenant", "docs/launch", "Launch", "details"))
    with pytest.raises(RuntimeError, match="cancel publication"):
        with engine.mental_model_guard("tenant"):
            assert engine.knowledge_page_archive("tenant", key)
            assert engine.knowledge_page_get("tenant", key).status == "archived"
            raise RuntimeError("cancel publication")
    page = engine.knowledge_page_get("tenant", key)
    assert (page.status, page.version) == ("active", 1)


def test_local_projection_lookups_track_new_rows_without_repeated_full_scans():
    from datetime import UTC, datetime, timedelta
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.observations import Observation

    class Rows(dict):
        visits = 0

        def __iter__(self):
            for key in super().__iter__():
                self.visits += 1
                yield key

        def items(self):
            return ((key, self[key]) for key in self)

    engine = LocalMemoryEngine()
    engine.knowledge_pages, engine.observations = Rows(), Rows()
    base = datetime(2026, 1, 1, tzinfo=UTC)
    for i in range(36):
        name = f"note{i:02}"
        t = "bob" if i % 2 else "alice"
        engine.observation_upsert(Observation(t, "u", "me", name, name, created_at=base + timedelta(seconds=i)))
        engine.knowledge_page_create(KnowledgePage(t, name, name, "body", user_id="u"))
        assert engine.observation_list(t, limit=1)[0].content == name
        assert engine.knowledge_page_get(t, user_id="u", path=name).title == name
        assert engine.knowledge_page_list(t, user_id="u", folder=name, limit=1)[0].title == name
    assert engine.observation_list("alice", limit=1)[0].content == "note34"
    page = engine.knowledge_page_get("alice", user_id="u", path="note08")
    page.path = "folder/renamed"
    engine.knowledge_page_update(page)
    assert engine.knowledge_page_get("alice", user_id="u", path="note08") is None
    assert engine.knowledge_page_list("alice", folder="folder")[0].title == "note08"
    assert engine.knowledge_pages.visits <= 72
    assert engine.observations.visits <= 72


def test_local_projection_order_survives_reopen_discard_and_failed_writes(tmp_path, monkeypatch):
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.observations import Observation

    store = tmp_path / "memory.json"
    engine = LocalMemoryEngine(store_path=store)
    page = KnowledgePage("t", "first", "First", "body")
    obs = Observation("t", "alice", "team", "topic", "first")
    engine.knowledge_page_create(page)
    engine.observation_upsert(obs)
    engine.branch("test", tenant_id="t")
    engine.knowledge_page_create(KnowledgePage("t", "second", "Second", "body"), branch="test")
    assert [p.path for p in engine.knowledge_page_list("t", branch="test")] == ["second"]
    assert [o.content for o in engine.observation_list("t")] == ["first"]
    engine.discard("test", tenant_id="t")
    assert engine.knowledge_page_list("t", branch="test") == []
    with _failed_receipt(engine, monkeypatch):
        engine.knowledge_page_create(KnowledgePage("t", "not-saved", "Gone", "body"))
    with _failed_receipt(engine, monkeypatch):
        engine.observation_upsert(Observation("t", "alice", "team", "topic2", "withdrawn"))
    assert [p.path for p in engine.knowledge_page_list("t")] == ["first"]
    assert [o.content for o in engine.observation_list("t")] == ["first"]
    other = LocalMemoryEngine(store_path=store, read_only=True)
    assert other.knowledge_page_get("t", path="first").title == "First"
    assert other.observation_list("t")[0].content == "first"
    page.path = "moved"
    with engine.store_operation():
        engine.knowledge_page_update(page)
        engine.observation_upsert(Observation("t", "alice", "team", "topic3", "added"))
    with other.store_operation():
        assert other.knowledge_page_get("t", path="first") is None
        assert other.knowledge_page_get("t", path="moved").title == "First"
        assert [o.content for o in other.observation_list("t")] == ["added", "first"]


@pytest.mark.parametrize("explicit", [True, False], ids=["manual", "retired-source"])
def test_observation_retraction_invalidates_revision_and_stored_vector(engine_tenant, explicit):
    from mnemosyne.observations import Observation, ObservationConflict

    engine, tenant = engine_tenant
    cid = seed_evidence(engine, tenant, "u", "old source")
    key = engine.observation_upsert(Observation(tenant, "u", "s", "tag", "original", source_evidence_cids=[cid]))
    assert engine.set_observation_embedding(tenant, key, [0.25] * 1024, space="obs-v1")
    before = engine.observation_get(tenant, key)
    if explicit:
        assert engine.observation_retract(tenant, key)
    else:
        assert engine.retire_evidence(tenant, cid)
    result = engine.observation_get(tenant, key)
    assert (result.status, result.version) == ("retracted", before.version + 1)
    assert result.standing == (0.0 if explicit else 0.2)
    assert engine.observation_get(tenant, key, validate_custody=False).to_dict() == result.to_dict()
    with pytest.raises(ObservationConflict):
        engine.save_observation_record(tenant, key, before.to_dict(), expected_version=before.version)
    if isinstance(engine, LocalMemoryEngine):
        identity = "observation", tenant, "main", key
        assert identity not in engine._item_embeddings and identity not in engine._item_embedding_spaces
    elif isinstance(engine, SqliteEngine):
        row = engine._connect(tenant).execute(
            "SELECT embedding, embedding_space FROM observations WHERE observation_id = ?", (key,)
        ).fetchone()
        assert tuple(row) == (None, None)
    else:
        from mnemosyne.ids import stable_uuid
        with engine.connect() as conn, conn.cursor() as cur:
            engine._set_tenant(cur, stable_uuid("tenant", tenant))
            cur.execute("SELECT embedding, embedding_space FROM observations WHERE observation_id = %s", (key,))
            assert cur.fetchone() == (None, None)


def test_single_observation_checks_even_quote_only_sources_in_one_read(engine_tenant):
    from mnemosyne.observations import Observation

    engine, tenant = engine_tenant
    refs = [seed_evidence(engine, tenant, "u", f"note {n}") for n in range(8)]
    key = engine.observation_upsert(Observation(tenant, "u", "s", "tag", "summary",
        proof_quotes=[{"cid": cid, "quote": f"note {n}"} for n, cid in enumerate(refs)]))
    with trace_sql(engine, tenant) as queries:
        assert engine.observation_get(tenant, key).status == "active"
    assert engine.retire_evidence(tenant, refs[-1])
    assert engine.observation_get(tenant, key).status == "retracted"
    assert len(sql_reads(queries, "evidence")) <= 1


def test_local_failed_erasure_preserves_projections_vectors_and_saved_records(tmp_path, monkeypatch):
    from mnemosyne.experience.runtime import LearningRuntime
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.observations import Observation

    store = tmp_path / "memory.json"
    engine = LocalMemoryEngine(store_path=store)
    cid = seed_evidence(engine, "tenant", "u", "note", embedding=[0.1] * 1024)
    obs = engine.observation_upsert(Observation("tenant", "u", "s", "title", "note", source_evidence_cids=[cid]))
    key = engine.knowledge_page_create(KnowledgePage("tenant", "work/note", "Note", "note", source_observation_ids=[obs]))
    assert engine.set_observation_embedding("tenant", obs, [0.25] * 1024, space="projection")
    assert engine.set_knowledge_page_embedding("tenant", key, [0.5] * 1024, space="projection")
    assert engine.set_evidence_segment_vectors("tenant", cid, [(0, 4, [0.1] * 1024)], space="projection")
    before = store.read_bytes()

    def fail_learning(*args, **kwargs):
        raise RuntimeError("aborted learning erasure")

    for fail in ("persist", "learning"):
        if fail == "persist":
            with _failed_receipt(engine, monkeypatch):
                engine.forget("tenant", cid)
        else:
            with monkeypatch.context() as patch:
                patch.setattr(LearningRuntime, "erase", fail_learning)
                with pytest.raises(RuntimeError, match="aborted learning erasure"):
                    engine.forget("tenant", cid)
        assert store.read_bytes() == before
        assert engine.get_evidence("tenant", cid).content == "note"
        assert engine.observation_get("tenant", obs).content == "note"
        assert engine.knowledge_page_get("tenant", key).content_markdown == "note"
        assert engine._segment_vectors["tenant", "main", cid][0][-1] == [0.1] * 1024
        for kind, identifier, value in (("observation", obs, 0.25), ("knowledge_page", key, 0.5)):
            vector_key = kind, "tenant", "main", identifier
            assert engine._item_embeddings[vector_key] == [value] * 1024
            assert engine._item_embedding_spaces[vector_key] == "projection"


def test_automatic_page_revocation_follows_cycles_once_and_retains_unrelated_pages():
    from mnemosyne.knowledge_pages import scrub_automatic_pages

    class Link(dict):
        visits = 0

        def get(self, *args):
            Link.visits += 1
            return super().get(*args)

    pages = []
    for i in range(64):
        pages.append({
            "page_id": str(i), "path": f"work/topic/{i}", "title": "original", "content_markdown": "body",
            "source_evidence_cids": ["withdrawn" if i == 0 else "live"], "status": "archived" if i == 3 else "active",
            "maintenance": {"schema": "mnemosyne.automatic-knowledge/v1", "topic_key": i,
                            "related_topics": [Link(path=f"work/topic/{(i - 1) % 63 if i < 63 else i}")],
                            "context": {"owners": ["u"]}, "embedding": [0.25] * 256},
        })
    scrubbed = scrub_automatic_pages(pages, {"withdrawn"})
    assert [p["page_id"] for p in scrubbed] == [str(i) for i in range(63)]
    assert scrubbed[3]["status"] == "archived" and scrubbed[62]["status"] == "stale"
    assert all(not p["content_markdown"] and "embedding" not in p["maintenance"] for p in scrubbed)
    scrubbed[1]["maintenance"]["context"]["owners"].clear()
    assert pages[1]["maintenance"]["context"]["owners"] == ["u"]
    assert Link.visits <= 2 * len(pages)


def test_erasure_avoids_reading_unrelated_projection_bodies_and_vectors(engine_tenant, monkeypatch):
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.observations import Observation

    engine, tenant = engine_tenant
    old, keep = (seed_evidence(engine, tenant, "u", text) for text in ("old note", "kept note"))
    ids = []
    for cid, word in ((old, "old"), (keep, "kept")):
        obs = engine.observation_upsert(Observation(
            tenant, "u", "work", word, word, proof_quotes=[{"cid": cid, "quote": word}],
        ))
        page = engine.knowledge_page_create(KnowledgePage(tenant, f"docs/{word}", word, word, source_observation_ids=[obs]))
        assert engine.set_observation_embedding(tenant, obs, [0.25] * 1024, space="projection")
        assert engine.set_knowledge_page_embedding(tenant, page, [0.5] * 1024, space="projection")
        ids.append((obs, page))

    fields = set()
    with monkeypatch.context() as patch:
        if isinstance(engine, SqliteEngine):
            import sqlite3

            conn = engine._connect(tenant)
            authorize = conn._authorize_source

            def track(action, table, field, *args):
                if action == sqlite3.SQLITE_READ and table in {"observations", "knowledge_pages"}:
                    fields.add(field)
                return authorize(action, table, field, *args)

            patch.setattr(conn, "_authorize_source", track)
        elif not isinstance(engine, LocalMemoryEngine):
            execute = engine._psycopg.Cursor.execute

            def inspect_columns(cursor, *args, **kwargs):
                result = execute(cursor, *args, **kwargs)
                names = {col.name for col in (cursor.description or ())}
                if names & {"observation_id", "page_id"}:
                    fields.update(names)
                return result
            patch.setattr(engine._psycopg.Cursor, "execute", inspect_columns)
        assert engine.forget(tenant, old)["erased"]
    assert engine.observation_get(tenant, ids[0][0]).content == "[erased]"
    assert engine.knowledge_page_get(tenant, ids[0][1]).content_markdown == ""
    assert engine.observation_get(tenant, ids[1][0]).content == "kept"
    assert engine.knowledge_page_get(tenant, ids[1][1]).content_markdown == "kept"
    assert not engine.set_knowledge_page_embedding(tenant, ids[1][1], [0.25] * 1024,
                                                   space="projection", only_if_missing=True)
    if not isinstance(engine, LocalMemoryEngine):
        assert "page_id" in fields or "observation_id" in fields
        assert fields.isdisjoint({"embedding", "content", "content_markdown"}), fields


@pytest.mark.parametrize("derived", [False, True])
def test_retiring_one_source_invalidates_only_its_dependents(engine_tenant, derived):
    store, tenant = engine_tenant
    cids, saved = {}, {}
    for name in ("budget", "launch"):
        cid = cids[name] = seed_evidence(store, tenant, "alice", f"My {name} plan.")
        if derived:
            for depth in range(2):
                cid = seed_evidence(store, tenant, "alice", f"My {name} summary {depth}.",
                                    metadata={"source_evidence_cids": [cid]})
        saved[name] = store.save_mental_model_record(tenant, name, {
            "tenant_id": tenant, "branch": "main", "model_id": name, "owner_id": "alice",
            "name": name, "question": f"What about {name}?", "scope": {}, "status": "ready",
            "created_at": "2026-11-15T00:00:00+00:00", "updated_at": "2026-11-15T00:00:00+00:00",
            "answer": {"text": name, "citations": []}, "source_evidence_cids": [cid], "revisions": [],
            "corpus_fingerprint": "current",
        })
    assert store.retire_evidence(tenant, cids["launch"])
    assert store.get_mental_model_record(tenant, "launch")["answer"] is None
    assert store.get_mental_model_record(tenant, "budget") == saved["budget"]


@pytest.mark.parametrize("kind", ["automatic", "manual", "retired"])
def test_forget_removes_page_title_from_audit_history_but_preserves_event(engine_tenant, kind):
    from mnemosyne.answering import AnswerReadContext
    from mnemosyne.knowledge_maintenance import KnowledgeMaintenanceWorker
    from mnemosyne.knowledge_pages import KnowledgePage
    from tests.records import seed_assertion

    store, tenant = engine_tenant
    marker = "Myrtalune"
    user = "owner"
    text = f"{marker} runs Debian. {marker} hosts our deployment service."
    cids = []
    if kind != "manual":
        for predicate, value in (("runs", "Debian"), ("hosts", "our deployment service")):
            quote = f"{marker} {predicate} {value}."
            cid = seed_evidence(store, tenant, user, quote, trust_tier=1)
            cids.append(cid)
            seed_assertion(store, tenant, marker, predicate, value, user_id=user, status="active", trust_tier=1,
                           source_evidence_cids=[cid], calibration={
                               "projection_kind": "direct_user", "epistemic_class": "direct_user",
                               "source_spans": [{"cid": cid, "start": 0, "end": len(quote), "quote": quote}],
                           })
        ctx = AnswerReadContext(tenant, user_id=user, role="agent", source_trust_tier=1)
        assert KnowledgeMaintenanceWorker(store, ctx).run_once()["created"] == 1
    else:
        cid = seed_evidence(store, tenant, user, text, trust_tier=1)
        cids.append(cid)
        store.knowledge_page_create(KnowledgePage(
            tenant, "work/review", marker, text, user_id=user, source_evidence_cids=[cid], page_id="page-plain",
        ))
    page = store.knowledge_page_list(tenant)[0]
    assert page.title == marker
    store.record_audit_event(tenant, "owner", "schedule", page.page_id, {"calendar": "Tuesday"})
    if kind == "retired":
        assert store.retire_evidence(tenant, cids[0])
    for cid in cids:
        assert store.forget(tenant, cid)["erased"]
    scrubbed = store.knowledge_page_get(tenant, page_id=page.page_id, validate_custody=False)
    assert scrubbed.status == "stale" and marker.lower() not in repr(scrubbed).lower()
    audit = store.export_tenant(tenant)["audit_log"]
    assert [e["diff"].get("calendar") for e in audit if e["op"] == "schedule"] == ["Tuesday"]
    events = [e for e in audit if "knowledge_page" in e["op"]]
    assert events and marker.lower() not in repr(events).lower()


def test_assertion_checks_reuse_cited_source_metadata_without_reading_bodies(engine_tenant):
    import re
    from tests.records import seed_assertion

    engine, tenant = engine_tenant
    first, repeat, second = [
        seed_evidence(engine, tenant, "u", f"source {n}", source_identity=root)
        for n, root in enumerate(("a", "a", "b"))
    ]
    echo = seed_evidence(engine, tenant, "u", "a generated echo", actor="assistant")
    missing = "a" * 64

    def write(cids):
        return seed_assertion(engine, tenant, "fox", "den", "wood", user_id="u",
                              source_evidence_cids=cids, scope={"schema_congruent": True})

    with trace_sql(engine, tenant) as queries:
        key = write([first, repeat, first, echo, missing])
    row, = engine.assertions_citing(tenant, [first])
    assert row.status == "contested"
    monitor = row.calibration["reality_monitoring"]
    assert monitor["classes"] == {"grounded": 2, "self_generated": 1, "unknown": 1}
    fast = row.calibration["schema_fast_path"]
    assert fast["corroboration_count"] == 1
    assert sorted(r["reason"] for r in fast["rejected_corroborators"]) == [
        "duplicate_source_root", "missing", "not_grounded:self_generated",
    ]
    assert write([second]) == key
    updated, = engine.assertions_citing(tenant, [second])
    assert updated.status == "active"
    assert updated.calibration["schema_fast_path"]["corroboration_count"] == 2
    assert updated.calibration["reality_monitoring"]["source_count"] == 5

    reads = sql_reads(queries, "evidence")
    assert len(reads) <= 1, "one batch should feed monitoring, corroboration and vector eligibility"
    for sql in reads:
        columns = sql.partition(" from ")[0]
        assert not re.search(r"\b(content|embedding)\b|\*", columns), columns


def test_expiry_drops_support_without_a_write_and_cannot_activate_a_new_fact(engine_tenant, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from mnemosyne import _engine_common
    from mnemosyne.observations import Observation
    from tests.records import sample_hit, seed_assertion

    engine, tenant = engine_tenant
    now = datetime(2040, 1, 1, tzinfo=UTC)
    until = (now + timedelta(seconds=1)).isoformat()
    fields = [{}, {"metadata": {"expires_at": until}}, {"metadata": {"valid_until": until}},
              {"access_policy": {"expires_at": until}}, {"metadata": {"valid_until": "malformed"}}]
    cids = [seed_evidence(engine, tenant, "alice", f"Report {n}: server is blue.", session_id=f"source{n}", **props)
            for n, props in enumerate(fields)]
    hit = sample_hit("server", "Server is blue.", 1.0, tenant_id=tenant, kind="assertion", provenance=cids)
    monkeypatch.setattr(_engine_common, "utc_now", lambda: now)

    def check(n):
        with trace_sql(engine, tenant) as queries:
            _, report = next(engine._standing_sources([hit]))
        assert {row["cid"] for row in report["accepted_corroborators"]} == set(cids[:n])
        assert [row["reason"] for row in report["rejected_corroborators"]] == ["expired"] * (len(cids) - n)
        assert len(sql_reads(queries, "evidence")) <= 1

    check(4)
    now += timedelta(seconds=1)
    check(1)
    seed_assertion(engine, tenant, "server", "is", "blue", user_id="alice", source_evidence_cids=cids,
                   scope={"schema_congruent": True})
    fact, = engine.assertions_citing(tenant, [cids[0]])
    assert fact.status == "contested"
    assert fact.calibration["schema_fast_path"]["corroboration_count"] == 1
    obs = Observation(tenant, "alice", "server", "color", "Server is blue.", source_evidence_cids=cids)
    key = engine.observation_upsert(obs)
    assert engine.observation_get(tenant, key, validate_custody=False).independent_source_count == 1


def test_standing_batches_live_citations_per_scope_and_rechecks_at_decision(engine_tenant):
    import re
    from tests.records import sample_hit

    engine, tenant = engine_tenant
    shared, repeat, other = [
        seed_evidence(engine, tenant, "u", f"standing source {i}", source_identity=root)
        for i, root in enumerate(("a", "a", "b"))
    ]
    echo = seed_evidence(engine, tenant, "u", "echo of the finding", actor="assistant")

    def claim(name, *sources, branch="main", owner=tenant):
        return sample_hit(name, name, 1.0, tenant_id=owner, branch=branch, kind="assertion",
                          provenance=list(sources), metadata={"reality_class": "grounded",
                          "independent_corroboration": {"independent_corroboration_count": 99}})

    hits = [claim("one", shared, repeat, shared, echo), claim("two", other, shared),
            claim("two", shared, branch="elsewhere"), claim("missing", "4" * 64),
            claim("foreign", shared, owner=tenant + "-other"),
            sample_hit(shared, "standing source 0", 1.0, tenant_id=tenant, metadata={"reality_class": "grounded"})]

    def counts(rows):
        return [(row["independent_corroboration_count"], row["self_generated_corroboration_count"],
                 row["rejected_corroboration_count"]) for row in rows]

    with trace_sql(engine, tenant) as rank_reads:
        ranked = engine._apply_standing_scores(hits)
    by_id = {(h.tenant_id, h.branch, h.id): h.metadata["standing"]["explain"]["inputs"] for h in ranked}
    assert counts(by_id[h.tenant_id, h.branch, h.id] for h in hits) == [
        (1, 1, 2), (2, 0, 0), (0, 0, 1), (0, 0, 1), (0, 0, 1), (1, 0, 0),
    ]
    engine.forget(tenant, shared)
    with trace_sql(engine, tenant) as decision_reads:
        rows = engine._reality_monitoring_report(hits)["standing"]["hits"]
    assert [r["hit_id"] for r in rows] == [h.id for h in hits]
    assert counts(r["explain"]["inputs"] for r in rows) == [
        (1, 1, 2), (1, 0, 1), (0, 0, 1), (0, 0, 1), (0, 0, 1), (0, 0, 1),
    ]
    for queries in (rank_reads, decision_reads):
        columns = [q.partition(" from ")[0] for q in sql_reads(queries, "evidence")]
        assert len(columns) <= 3, "two branches and one other tenant"
        assert not any(re.search(r"\b(content|embedding)\b|\*", cols) for cols in columns)
