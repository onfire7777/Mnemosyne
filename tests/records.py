"""Common test records. Keep tenant, owner, content and expected results at the call site."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
import re
from typing import TYPE_CHECKING, Any

from mnemosyne.models import Actor, Assertion, Evidence, Hit, HitKind, Relation

if TYPE_CHECKING:
    from mnemosyne.engine import MemoryEngine


def seed_orphan_receipt(engine: MemoryEngine, tenant: str, event_id: str) -> None:
    """Model an imported receipt without the transition it would acknowledge."""
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.ids import stable_uuid
    from mnemosyne.sqlite_engine import SqliteEngine

    args = ("fixture", "orphan", None, {})
    if isinstance(engine, LocalMemoryEngine):
        engine._audit(tenant, *args, event_id=event_id)
    elif isinstance(engine, SqliteEngine):
        with engine._connect(tenant) as conn:
            engine._audit_row(conn, tenant, *args, event_id=event_id)
    else:
        key = stable_uuid("tenant", tenant)
        with engine.connect() as conn, conn.cursor() as cur:
            engine._set_tenant(cur, key)
            assert engine._audit(cur, key, *args, event_id=event_id)


def seed_evidence(
    engine: MemoryEngine, tenant: str, user: str, content: str, *,
    actor: Actor = "user", source_type: str = "chat", store_branch: str = "main", **fields: Any,
) -> str:
    """The destination store_branch can differ from the branch declared on the record."""
    row = Evidence(tenant, user, actor, source_type, content, **fields)
    return engine.append_evidence(row, branch=store_branch)


def seed_assertion(
    engine: MemoryEngine, tenant: str, subject: str, predicate: str, value: str, *,
    store_branch: str = "main", **fields: Any,
) -> str:
    return engine.upsert_assertion(Assertion(tenant, subject, predicate, value, **fields), branch=store_branch)


def seed_relation(
    engine: MemoryEngine, tenant: str, source: str, predicate: str, target: str, *,
    store_branch: str = "main", **fields: Any,
) -> str:
    return engine.add_relation(Relation(tenant, source, predicate, target, **fields), branch=store_branch)


def reference_relation_security(engine, relation, *, branch, include_quarantined, max_trust,
                                max_sensitivity, access_context):
    """Recompute from detached source rows, independently of graph and row caches."""
    from mnemosyne.access_policy import may_read_item
    from mnemosyne.retrieval import derived_evidence_readable, is_retired_summary_metadata

    rows = []
    for cid in relation.source_evidence_cids:
        row = engine.get_evidence(relation.tenant_id, cid, branch)
        if (row is None or row.trust_tier > max_trust or row.sensitivity > max_sensitivity
                or not include_quarantined and row.metadata.get("quarantine_reason")
                or is_retired_summary_metadata(row.metadata)):
            return None
        if not derived_evidence_readable(
            engine, row, tenant_id=row.tenant_id, branch=branch,
            filt={**access_context, "include_quarantined": include_quarantined}, policy=engine.policy,
        ):
            return None
        decision = may_read_item(item_tenant_id=row.tenant_id, sensitivity=row.sensitivity,
                                 access_policy=row.access_policy, context=access_context,
                                 policy_max_sensitivity=engine.policy.max_sensitivity)
        if not decision.allowed or decision.redacted:
            return None
        rows.append(row)
    if not rows:
        return None
    classes = [engine._classify_evidence_reality(row) for row in rows]
    return {
        "trust_tier": max(row.trust_tier for row in rows),
        "sensitivity": max(row.sensitivity for row in rows),
        "reality_class": engine._aggregate_reality_classes(classes),
        "source_evidence_status": "source_evidence_visible",
        "independent_corroboration": engine._independent_corroboration_report_from_evidence(rows),
        "source_evidence_security": [
            dict(cid=row.cid, trust_tier=row.trust_tier, sensitivity=row.sensitivity,
                 reality_class=reality, access_policy_enforced=True)
            for row, reality in zip(rows, classes, strict=True)
        ],
    }


def sample_hit(
    identifier: str, text: str, score: float, *, tenant_id: str = "t",
    kind: HitKind = "evidence", channel: str = "lexical", branch: str = "main", **fields: Any,
) -> Hit:
    return Hit(identifier, kind, tenant_id, branch, text, score, channel, **fields)

def sql_reads(statements, *tables):
    """Count a batch read whether the table drives the query or is joined to the keys."""
    source = re.compile(r"\b(?:from|join) (?:" + "|".join(map(re.escape, tables)) + r")\b")
    normalized = (" ".join(q.lower().split()) for q in statements)
    return [q for q in normalized if q.startswith(("select ", "with ")) and source.search(q)]


def database_peer(engine):
    """A separate connection to the same store, when the engine supports one."""
    from mnemosyne.postgres_engine import PostgresEngine
    from mnemosyne.sqlite_engine import SqliteEngine

    if isinstance(engine, SqliteEngine):
        return SqliteEngine(engine.root_dir)
    if isinstance(engine, PostgresEngine):
        return PostgresEngine(engine.dsn, require_safe_role=True)
    return None


@contextmanager
def trace_sql(engine, tenant, *, before=None):
    """Record actual backend statements only during one test operation."""
    import pytest
    from mnemosyne.postgres_engine import PostgresEngine
    from mnemosyne.sqlite_engine import SqliteEngine

    statements = []

    def record(sql):
        statements.append(sql)
        if before:
            before(sql)

    if isinstance(engine, SqliteEngine):
        conn = engine._connect(tenant)
        conn.set_trace_callback(record)
        try:
            yield statements
        finally:
            conn.set_trace_callback(None)
    elif isinstance(engine, PostgresEngine):
        execute = engine._psycopg.Cursor.execute

        def trace(cur, sql, *args, **kwargs):
            record(str(sql))
            return execute(cur, sql, *args, **kwargs)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(engine._psycopg.Cursor, "execute", trace)
            yield statements
    else:
        yield statements


def observe_backend_pids(monkeypatch, engine):
    """Capture the PostgreSQL sessions actually leased by the tested worker."""
    pids, connect = [], engine.connect

    @contextmanager
    def tracked_connect():
        with connect() as conn:
            pids.append(conn.info.backend_pid)
            yield conn

    monkeypatch.setattr(engine, "connect", tracked_connect)
    return pids


def assert_pg_blocked(engine, pids, worker, *, blocker=None, mode=None, observer=None):
    """Verify a worker session is waiting specifically on the uncommitted operation."""
    import time

    if blocker is None:
        blocker = engine._source_transaction_state()["connection"].info.backend_pid
    sql = ("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE pid = ANY(%s) AND NOT granted "
           "AND %s = ANY(pg_blocking_pids(pid))")
    if mode:
        sql += " AND locktype = 'advisory' AND mode = %s"
    deadline = time.monotonic() + (3 if mode == "ShareLock" else 5)
    with (nullcontext(observer) if observer else engine._psycopg.connect(engine.dsn, autocommit=True)) as conn:
        while not pids or not conn.execute(sql + ")", [pids.copy(), blocker] + ([mode] if mode else [])).fetchone()[0]:
            if worker.done():
                worker.result()  # preserve the real writer exception
                raise AssertionError("worker completed without the expected contention")
            assert time.monotonic() < deadline, "worker did not block on the expected transaction"
            time.sleep(0.01)


def registered_owner(sql, params):
    """Answer the registered-owner query in transaction doubles. Live cases exercise actual collisions."""
    if "set_config('mnemosyne.tenant_id'" in sql and "JOIN tenants" in sql:
        from mnemosyne.ids import stable_uuid

        name, key = params
        assert key == stable_uuid("tenant", name)
        return {"name": name}
    return None

def export_store(backend, store):
    """Read the complete store through its public export contract for backup assertions."""
    from contextlib import closing
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.sqlite_engine import SqliteEngine

    with closing(SqliteEngine(store) if backend == "sqlite" else LocalMemoryEngine(store_path=store, read_only=True)) as engine:
        return engine.export_all()
