from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.models import Evidence
from mnemosyne.sqlite_engine import SqliteEngine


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
    keep = engine.append_evidence(
        Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat",
                 content="kept row", metadata={"workspace": "/repo/a"})
    )
    gone = engine.append_evidence(
        Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat",
                 content="erased row", metadata={"workspace": "/repo/b"})
    )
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
        return engine.append_evidence(
            Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat",
                     content=text, metadata={"source_timezone": "UTC"})
        )

    old = add("Yesterday I adopted a cat named Miso.")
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
    assert fresh[old][0] and fresh[old][1] >= 1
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


def test_postgres_backfill_waits_for_a_trigger_that_ignores_anchor_version() -> None:
    psycopg = pytest.importorskip("psycopg")

    from mnemosyne.postgres_engine import PostgresEngine, _cid_to_bytes, _stable_uuid

    dsn = _pg_dsn()
    engine = PostgresEngine(dsn)
    tenant = f"t-sw-es-oldtrigger-{uuid4()}"
    cid = engine.append_evidence(
        Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat", content="Yesterday I swam.")
    )
    # Swapping in an older release's trigger is a schema change: it needs the schema owner, not the runtime role.
    with psycopg.connect(os.environ.get("MNEMOSYNE_POSTGRES_ADMIN_DSN") or dsn, autocommit=True) as conn:
        current = conn.execute(
            "SELECT pg_get_functiondef('mnemosyne_record_source_change'::regproc)"
        ).fetchone()[0]
        conn.execute(current.replace("'anchor_version', ", ""))  # an older release's trigger
        try:
            engine._set_tenant(conn.cursor(), _stable_uuid("tenant", tenant))
            conn.execute("UPDATE evidence SET anchor_version = 0 WHERE cid = %s", (_cid_to_bytes(cid),))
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

    dsn = _pg_dsn()
    role = "sw_es_no_meta_grant"
    with psycopg.connect(dsn, autocommit=True) as conn:
        if not conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]:
            pytest.skip("needs a superuser DSN to create a role")
        conn.execute(f"DROP ROLE IF EXISTS {role}")
        conn.execute(f"CREATE ROLE {role} LOGIN")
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
                engine.append_evidence(
                    Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat", content="refused")
                )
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
    engine.append_evidence(
        Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat", content=private, sensitivity=2)
    )
    provider.embedded.clear()
    filt = {"tenant_id": tenant, "user_id": "u", "principal": "u", "role": "agent"}
    hits = engine.vector_search("tomatoes garden", 10, filt)
    assert private not in provider.embedded and all(private not in batch for batch in provider.batches)
    assert provider.sensitive.count(private) == 1
    assert any(hit.text == private for hit in hits)
    # Every on-read miss went out in one batch; the only plain embed is the query.
    assert len(provider.batches) <= 1
    assert all(text not in provider.embedded for text in public)


def test_branch_indexed_store_bulk_copy_equals_item_by_item_rebuild() -> None:
    from mnemosyne.branch_index import BranchIndexedStore
    from mnemosyne.cid_lists import evidence_tracked
    from mnemosyne.models import Assertion

    rows = [
        Assertion(tenant_id=t, subject="user", predicate=p, object=f"o{i}", user_id="u", branch=b)
        for i, (t, b, p) in enumerate(
            [("t1", "main", "likes"), ("t2", "main", "lives_in"), ("t1", "c1", "likes"), ("t1", "main", "residence")]
        )
    ]
    store = BranchIndexedStore({f"k{i}": row for i, row in enumerate(rows)}, kind="assertion")
    clone, rebuilt = store.copy(), BranchIndexedStore(store, kind="assertion")
    views = lambda s: (  # noqa: E731
        list(s.items()), s._where,
        {k: list(v) for k, v in s._branch.items()}, {k: list(v) for k, v in s._branch_any.items()},
        {k: list(v) for k, v in s._tenant.items()}, {k: list(v) for k, v in s._peer.items()},
    )
    assert views(clone) == views(rebuilt)
    clone.pop("k0")
    assert "k0" in store and "k0" in store.in_branch("t1", "main")  # copy-on-write
    ev = Evidence(tenant_id="t1", user_id="u", actor="user", source_type="chat", content="x")
    evidence = BranchIndexedStore({"e": ev}, kind="evidence").copy()
    assert evidence_tracked(evidence["e"])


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
