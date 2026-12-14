"""Live transaction-lifetime regressions for tenant source/publication guards.

Only participating engine writes are serialized; arbitrary SQL is not covered.
"""

from concurrent.futures import ThreadPoolExecutor
import os
from uuid import uuid4

import pytest

from mnemosyne.mental_model_storage import MentalModelConflict
from mnemosyne.models import Assertion, Contradiction, Evidence, Justification, Preference, Relation
from mnemosyne.postgres_engine import PostgresEngine
from tests.records import assert_pg_blocked, observe_backend_pids, seed_assertion


@pytest.fixture(params=[True, False], ids=["pooled", "fresh"])
def engines(request):
    psycopg = pytest.importorskip("psycopg")
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
    publisher, writer, unrelated = [PostgresEngine(dsn) for _ in range(3)]
    for engine in (publisher, writer, unrelated):
        engine._conn_reuse = request.param
    tenant = f"publication-lifetime-{uuid4().hex}"
    publisher.ensure_tenant_and_branch(tenant)
    unrelated.ensure_tenant_and_branch(tenant + "-other")
    try:
        with psycopg.connect(dsn, autocommit=True) as observer:
            yield publisher, writer, unrelated, tenant, observer
    finally:
        for engine in (publisher, writer, unrelated):
            engine.close_connections()


def _evidence(tenant):
    return Evidence(
        tenant_id=tenant, user_id="owner", actor="user", source_type="chat",
        content="Synthetic publication-lock lifetime source.",
        access_policy={"tenant": tenant},
    )


def _write_source(engine, tenant, collection):
    if collection == "entities":
        return engine.register_entity(tenant, "Launch")
    if collection == "evidence":
        return engine.append_evidence(_evidence(tenant))
    if collection == "assertions":
        return engine.upsert_assertion(Assertion(
            tenant_id=tenant, user_id="owner", subject="Launch", predicate="uses",
            object="a source guard", access_policy={"tenant": tenant},
        ))
    if collection == "relations":
        return engine.add_relation(Relation(
            tenant_id=tenant, source="Launch", predicate="uses", target="a source guard",
            access_policy={"tenant": tenant},
        ))
    assert collection == "preferences"
    return engine.add_preference(Preference(
        tenant_id=tenant, user_id="owner", category="workflow", statement="Use source guards.",
        access_policy={"tenant": tenant},
    ))


_COLLECTIONS = ["evidence", "assertions", "relations", "preferences"]


@pytest.mark.parametrize("collection", _COLLECTIONS)
def test_live_source_write_waits_for_publication_without_blocking_other_tenants(engines, monkeypatch, collection):
    publisher, writer, unrelated, tenant, observer = engines
    pids = observe_backend_pids(monkeypatch, writer)
    key = "cid" if collection == "evidence" else "id"
    with ThreadPoolExecutor(max_workers=1) as pool:
        with publisher.mental_model_guard(tenant):
            blocker = publisher._active_mental_model_connection(tenant).info.backend_pid
            before = publisher.mental_model_source_revision(tenant)
            assert before == 0
            future = pool.submit(_write_source, writer, tenant, collection)
            assert_pg_blocked(publisher, pids, future, blocker=blocker, mode="ExclusiveLock", observer=observer)
            other_id = _write_source(unrelated, tenant + "-other", collection)
            assert other_id in {row[key] for row in unrelated.export_tenant(tenant + "-other")[collection]}
            assert publisher.mental_model_source_revision(tenant) == before
            assert publisher.export_tenant(tenant)[collection] == []
        source_id = future.result(timeout=10)
        assert source_id in {row[key] for row in publisher.export_tenant(tenant)[collection]}
        assert publisher.mental_model_source_revision(tenant) == before + 1


@pytest.mark.parametrize("collection", [*_COLLECTIONS, "entities"])
def test_failed_first_write_holds_guard_through_audit_and_rolls_back_setup(engines, monkeypatch, collection):
    import psycopg

    _, writer, _, tenant, observer = engines
    fresh = tenant + "-new"
    audit = writer._audit

    def fail_after_audit(cur, db_tenant, *args, **kwargs):
        audit(cur, db_tenant, *args, **kwargs)
        # A second session still cannot publish while the insertion is uncommitted.
        assert not observer.execute(
            "SELECT pg_try_advisory_xact_lock_shared(hashtextextended('mnemosyne.source_guard:' || %s::text, 0))",
            (str(db_tenant),),
        ).fetchone()[0]
        cur.execute("SELECT 1 / 0")

    monkeypatch.setattr(writer, "_audit", fail_after_audit)
    with pytest.raises(psycopg.errors.DivisionByZero):
        _write_source(writer, fresh, collection)
    assert observer.execute("SELECT 1 FROM tenants WHERE name = %s", (fresh,)).fetchone() is None


@pytest.mark.parametrize("operation", ["justification", "contradiction", "model"])
def test_failed_first_record_leaves_no_tenant_or_cross_tenant_reference(engines, operation):
    _, writer, _, tenant, observer = engines
    fresh = tenant + "-new"
    if operation == "model":
        record = dict(tenant_id=fresh, model_id="m", branch="main", owner_id="owner", name="Launch",
                      question="When?", created_at="2026-01-01", updated_at="2026-01-01", scope={},
                      status="pending", revisions=[], answer=None, corpus_fingerprint=None)
        with pytest.raises(MentalModelConflict):
            writer.save_mental_model_record(fresh, "m", record, expected_version=1)
    else:
        a, b = [seed_assertion(writer, tenant, "Launch", "date", day) for day in ("Monday", "Friday")]
        with pytest.raises(ValueError, match="assertion"):
            if operation == "justification":
                writer.add_justification(Justification(fresh, a))
            else:
                writer.add_contradiction(Contradiction(fresh, a, b))
    assert observer.execute("SELECT 1 FROM tenants WHERE name = %s", (fresh,)).fetchone() is None


@pytest.mark.parametrize("engine", ["postgres"], indirect=True)
@pytest.mark.parametrize("table,columns,values,identifier,branch", [
    ("evidence", "cid,user_id,actor,source_type,content",
     "uuid_send(k),k,'user','chat','batch source'", "encode(cid,'hex')", "main"),
    ("assertions", "id,subject,predicate,object,confidence", "k,'Branch','hosts',k::text,0.7", "id::text", "main"),
    ("relations", "id,source,predicate,target", "k,'Branch','hosts',k::text", "id::text", "main"),
    ("preferences", "id,user_id,category,statement", "k,k,'workflow','Keep a source log'", "id::text", "*"),
])
def test_bulk_source_changes_reserve_one_revision_range_and_keep_every_identity(
        engine, table, columns, values, identifier, branch):
    """Measure real counter writes, including duplicate inputs, empty replays and erasure."""
    from mnemosyne.postgres_engine import _stable_uuid

    tenant = f"batch-{uuid4()}"
    db = _stable_uuid("tenant", tenant)
    engine.ensure_tenant_and_branch(tenant)
    keys = [uuid4() for _ in range(31)]
    insert = (f"INSERT INTO {table}(tenant_id,{columns}) SELECT %s,{values} FROM unnest(%s::uuid[]) AS src(k) "
              f"ON CONFLICT DO NOTHING RETURNING {identifier}")
    counter = ("SELECT n_tup_ins+n_tup_upd FROM pg_stat_xact_user_tables "
               "WHERE relid='memory_source_revisions'::regclass")

    with engine.connect() as conn, conn.cursor() as cur:
        engine._set_tenant(cur, db)
        cur.execute(counter)
        before = cur.fetchone()[0]
        cur.execute(insert, (db, keys + keys[:3]))
        inserted = [row[0] for row in cur.fetchall()]
        assert len(inserted) == len(keys)
        cur.execute(insert, (db, keys))
        assert cur.fetchall() == []
        cur.execute(counter)
        writes = cur.fetchone()[0] - before
    assert engine.mental_model_source_revision(tenant) == len(keys)
    assert engine.mental_model_source_changes(tenant, "main", 0) == [(table, branch, k) for k in inserted]
    assert engine.mental_model_source_changes(tenant, "elsewhere", 0) == (
        [(table, "*", k) for k in inserted] if branch == "*" else [])
    with engine.connect() as conn, conn.cursor() as cur:
        engine._set_tenant(cur, db)
        cur.execute(counter)
        before = cur.fetchone()[0]
        cur.execute(f"DELETE FROM {table} WHERE tenant_id=%s", (db,))
        assert cur.rowcount == len(keys)
        cur.execute("SELECT revision, collection, branch, item_id FROM memory_source_changes "
                    "WHERE tenant_id=%s ORDER BY revision", (db,))
        assert cur.fetchall() == [(i, "*", "*", "*") for i in range(len(keys)+1, 2*len(keys)+1)]
        cur.execute(counter)
        deletion_writes = cur.fetchone()[0] - before
    assert engine.mental_model_source_revision(tenant) == 2 * len(keys)
    assert engine.mental_model_source_changes(tenant, "main", 0) == [("*", "*", "*")]
    assert (writes, deletion_writes) == (1, 1)


def test_incomplete_revision_triggers_disable_both_model_and_graph_reuse():
    """A trigger name alone does not prove inserts and deletions invalidate cached answers."""
    if not (admin := os.environ.get("MNEMOSYNE_POSTGRES_ADMIN_DSN")):
        pytest.skip("needs a schema owner for a temporary table")
    tenant = f"partial-triggers-{uuid4()}"
    with PostgresEngine(admin, require_safe_role=False) as engine:
        assert engine.mental_model_source_revision(tenant) == 0
        with engine.mental_model_guard(tenant):
            conn = engine._active_mental_model_connection(tenant)
            # Shadow only in the pinned session. Never change a live table's triggers.
            conn.execute("CREATE TEMP TABLE relations (LIKE public.relations) ON COMMIT DROP")
            conn.execute("CREATE TRIGGER memory_source_change AFTER UPDATE ON pg_temp.relations "
                         "FOR EACH ROW EXECUTE FUNCTION mnemosyne_record_source_change()")
            assert engine.mental_model_source_revision(tenant) is None
            with conn.cursor() as cur:
                assert not engine._graph_schema(cur)
                cur.execute("CREATE FUNCTION pg_temp.unrelated() RETURNS trigger LANGUAGE plpgsql "
                            "AS 'BEGIN RETURN NULL; END'")
                cur.execute("CREATE OR REPLACE TRIGGER memory_source_change AFTER INSERT OR UPDATE OR DELETE "
                            "ON pg_temp.relations FOR EACH ROW EXECUTE FUNCTION pg_temp.unrelated()")
                assert engine.mental_model_source_revision(tenant) is None
                assert not engine._graph_schema(cur)
                cur.execute("CREATE OR REPLACE TRIGGER memory_source_change AFTER INSERT OR UPDATE OR DELETE "
                            "ON pg_temp.relations FOR EACH ROW EXECUTE FUNCTION mnemosyne_record_source_change()")
                assert engine.mental_model_source_revision(tenant) == 0
                assert engine._graph_schema(cur)
        assert engine.mental_model_source_revision(tenant) == 0


@pytest.mark.parametrize("engine", ["postgres"], indirect=True)
@pytest.mark.parametrize("lifecycle", [None, {"tier": "verbatim", "must_keep": True}])
def test_access_counters_leave_source_revisions_unchanged_but_policy_changes_invalidate(engine, lifecycle):
    from tests.records import sample_hit

    tenant = f"reads-{uuid4()}"
    ev = _evidence(tenant)
    if lifecycle:
        ev.metadata["lifecycle"] = lifecycle.copy()
    cid = engine.append_evidence(ev)
    hit = sample_hit(cid, ev.content, 1, tenant_id=tenant)
    revision = engine.mental_model_source_revision(tenant)
    assert revision == 1
    for count in (1, 2):
        assert engine._record_retrieval_access([hit]) == {"evidence": 1, "assertions": 0}
        stored = engine.get_evidence(tenant, cid).metadata["lifecycle"]
        assert stored["access_count"] == count and stored["last_accessed"]
        assert (lifecycle or {}).items() <= stored.items()
        assert engine.mental_model_source_revision(tenant) == revision
    assert engine.update_evidence_metadata(tenant, cid, {"lifecycle": {**stored, "tier": "new"}})
    assert engine.mental_model_source_revision(tenant) > revision
    assert engine.mental_model_source_changes(tenant, "main", revision) == [("evidence", "main", cid)]


def test_bulk_revision_ranges_stay_independent_across_tenants_and_roll_back_with_their_sources():
    if not (admin := os.environ.get("MNEMOSYNE_POSTGRES_ADMIN_DSN")):
        pytest.skip("needs a schema owner for a cross-tenant transaction")
    psycopg = pytest.importorskip("psycopg")
    ids = [uuid4() for _ in range(3)]
    with psycopg.connect(admin) as conn, conn.transaction(force_rollback=True):
        conn.execute("INSERT INTO tenants(id,name) SELECT k,k::text FROM unnest(%s::uuid[]) k", (ids,))
        conn.execute("INSERT INTO branches(tenant_id,name) SELECT k,'main' FROM unnest(%s::uuid[]) k", (ids,))
        conn.execute("INSERT INTO relations(tenant_id,source,predicate,target) "
                     "SELECT k,'project','uses',i::text FROM unnest(%s::uuid[]) WITH ORDINALITY t(k,n), "
                     "generate_series(1,n) i", (ids,))

        def revisions():
            return dict(conn.execute("SELECT tenant_id,revision FROM memory_source_revisions "
                                     "WHERE tenant_id=ANY(%s)", (ids,)).fetchall())

        starting = {tenant: i for i, tenant in enumerate(ids, 1)}
        assert revisions() == starting
        with conn.transaction(force_rollback=True):
            conn.execute("DELETE FROM relations WHERE tenant_id = ANY(%s)", (ids[:2],))
            assert revisions() == dict(zip(ids, (2, 4, 3), strict=True))
            assert conn.execute("SELECT tenant_id, count(*) FROM memory_source_changes "
                                "WHERE tenant_id=ANY(%s) AND item_id <> '*' GROUP BY tenant_id",
                                (ids,)).fetchall() == [(ids[2], 3)]
        assert revisions() == starting
        # A count alone would miss change rows attributed to another tenant.
        assert conn.execute("SELECT count(*) FROM relations r JOIN memory_source_changes c "
                            "ON r.tenant_id=c.tenant_id AND r.id::text=c.item_id "
                            "WHERE r.tenant_id=ANY(%s)", (ids,)).fetchone() == (6,)
