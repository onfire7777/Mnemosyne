"""Durable queue parity, including PostgreSQL without pgvector or an engine schema."""

import json
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from mnemosyne.queue import InProcessQueue, PostgresQueue, SqliteQueue


@pytest.fixture(scope="module")
def queue_dsn():
    dsn = os.environ.get("MNEMOSYNE_QUEUE_TEST_DSN")
    if not dsn:
        pytest.skip("MNEMOSYNE_QUEUE_TEST_DSN is not set")
    psycopg = pytest.importorskip("psycopg")
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    schema = "queue_review_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    scoped_dsn = make_conninfo(dsn, options=f"-c search_path={schema}")
    try:
        with psycopg.connect(scoped_dsn) as conn:
            conn.execute("CREATE TABLE tenants(id UUID PRIMARY KEY, name TEXT NOT NULL)")
            conn.execute(
                "CREATE FUNCTION mnemosyne_current_tenant() RETURNS UUID LANGUAGE SQL STABLE "
                "AS $$ SELECT nullif(current_setting('mnemosyne.tenant_id', true), '')::uuid $$"
            )
        yield scoped_dsn
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.mark.parametrize("kind_filter", [None, "work"])
@pytest.mark.parametrize(
    "first,second,expected",
    [
        ({"score": 1}, {"score": 2}, ["first", "second"]),
        ({"score": 0.5}, {"effective_score": "bad", "score": 0.9}, ["first", "second"]),
        ({"score": 0.5}, {"effective_score": None, "score": 0.9}, ["first", "second"]),
        ({"score": 0.5}, {"effective_score": -1, "score": 0.9}, ["first", "second"]),
        ({"score": 0.5}, {"effective_score": "9e-1"}, ["second", "first"]),
        ({"score": 0.5}, {"effective_score": "+.9"}, ["second", "first"]),
        ({"score": 0.5}, {"effective_score": True}, ["second", "first"]),
        ({"score": 0.5}, {"effective_score": "NaN", "score": 0.9}, ["first", "second"]),
        ({"score": 0.5}, {"effective_score": "Infinity"}, ["second", "first"]),
        ({"score": 0.5}, {"effective_score": "-Infinity"}, ["first", "second"]),
        ({"score": 0.5}, {"effective_score": "1e9999"}, ["second", "first"]),
        ({"score": 0.5}, {"effective_score": "1e-9999"}, ["first", "second"]),
        ({"score": 0.5}, {"effective_score": "1_000"}, ["second", "first"]),
        ({"score": 0.5}, {"effective_score": "0.9_0"}, ["second", "first"]),
        ({"score": 0.5}, {"effective_score": "0x10"}, ["first", "second"]),
        ({"score": 0.5}, {"effective_score": "0b11"}, ["first", "second"]),
        ({"score": 0.5}, {"effective_score": 10**400}, ["second", "first"]),
        ({"score": 0.5}, {"effective_score": -(10**400)}, ["first", "second"]),
    ],
)
def test_postgres_priority_matches_local(queue_dsn, kind_filter, first, second, expected):
    for queue in (InProcessQueue(), PostgresQueue(queue_dsn, uuid4().hex, require_safe_role=False)):
        for index, (label, priority) in enumerate((("first", first), ("second", second))):
            job = queue.enqueue("work", {"label": label, "write_priority": priority})
            created_at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=index)
            if isinstance(queue, InProcessQueue):
                job.created_at = created_at
            else:
                with queue.connect() as conn:
                    conn.execute("UPDATE runtime_jobs SET created_at = %s WHERE id = %s", (created_at, job.id))
        leased = [queue.lease(kind_filter), queue.lease(kind_filter)]
        assert [job.payload["label"] for job in leased] == expected
        assert queue.lease(kind_filter) is None


def test_postgres_lease_skips_locked_job_and_respects_kind(queue_dsn):
    queue = PostgresQueue(queue_dsn, uuid4().hex, require_safe_role=False)
    high = queue.enqueue("work", {"write_priority": {"score": 1}})
    low = queue.enqueue("work", {"write_priority": {"score": 0.2}})
    other = queue.enqueue("other", {"write_priority": {"score": 1}})
    with queue.connect() as conn:
        conn.execute("SELECT id FROM runtime_jobs WHERE id = %s FOR UPDATE", (high.id,))
        assert queue.lease("work").id == low.id
        assert queue.lease("work") is None
    assert queue.lease("work").id == high.id
    assert queue.lease().id == other.id


def test_postgres_completed_job_does_not_store_its_result_live(queue_dsn):
    queue = PostgresQueue(queue_dsn, uuid4().hex, require_safe_role=False)
    legacy = queue.enqueue("work", {})
    with queue.connect() as conn:  # a row finished by an older version, result kept
        conn.execute("UPDATE runtime_jobs SET status = 'complete', result = '\"forgotten text\"' WHERE id = %s",
                     (legacy.id,))
    queue.enqueue("work", {})
    leased = queue.lease()
    leased.result = {"answer": 42}
    queue.complete(leased.id)
    assert queue.jobs == {}
    assert leased.status == "complete" and leased.result == {"answer": 42}


def test_queue_reopen_preserves_valid_forced_isolation_and_repairs_drift(queue_dsn):
    queue = PostgresQueue(queue_dsn, uuid4().hex, require_safe_role=False)

    def policy():
        with queue.connect() as conn:
            return conn.execute("""
                SELECT p.oid, c.relrowsecurity, c.relforcerowsecurity,
                       pg_get_expr(p.polqual, c.oid), pg_get_expr(p.polwithcheck, c.oid)
                FROM pg_policy p JOIN pg_class c ON p.polrelid = c.oid
                WHERE p.polrelid = to_regclass('runtime_jobs')
                  AND p.polname = 'runtime_jobs_tenant_isolation'
            """).fetchone()

    original = policy()
    queue.ensure_schema()
    assert policy() == original
    with queue.connect() as conn:
        conn.execute("ALTER TABLE runtime_jobs NO FORCE ROW LEVEL SECURITY")
        conn.execute("ALTER POLICY runtime_jobs_tenant_isolation ON runtime_jobs WITH CHECK (false)")
    queue.ensure_schema()
    assert policy()[1:] == (True, True, "(tenant_id = mnemosyne_current_tenant())",
                           "(tenant_id = mnemosyne_current_tenant())")


@pytest.fixture(params=["sqlite", "postgres"])
def durable_pair(request, tmp_path):
    tenant = uuid4().hex
    if request.param == "sqlite":
        queues = [SqliteQueue(tmp_path, tenant) for _ in range(2)]
        try:
            yield queues
        finally:
            for queue in queues:
                queue.close()
    else:
        dsn = request.getfixturevalue("queue_dsn")
        yield [PostgresQueue(dsn, tenant, require_safe_role=False) for _ in range(2)]


def test_by_id_operations_apply_to_pending_jobs_without_taking_another_workers_lease(durable_pair):
    worker, admin = durable_pair
    worker.enqueue("work", {})
    active = worker.lease()
    pending = worker.enqueue("work", {})
    admin.fail(pending.id, "reschedule")
    admin.fail(active.id, "stale")
    assert admin.jobs[pending.id].status == "retry"
    admin.complete(pending.id)
    admin.complete(active.id)
    assert admin.jobs == {active.id: active}
    worker.complete(active.id)
    assert admin.snapshot() == {}


@pytest.mark.parametrize("operation", ["complete", "fail"])
def test_late_worker_cannot_finish_a_reassigned_job(durable_pair, operation):
    first, second = durable_pair
    first.enqueue("work", {})
    old = first.lease()
    if isinstance(first, SqliteQueue):
        first._conn.execute("UPDATE runtime_jobs SET updated_at = '2000-01-01T00:00:00Z'")
    else:
        with first.connect() as conn:
            conn.execute("UPDATE runtime_jobs SET updated_at = now() - interval '2 hours' WHERE id = %s", (old.id,))
    new = second.lease()
    assert new.id == old.id and new.attempts == 2
    with pytest.raises(RuntimeError, match="lease"):
        if operation == "fail":
            first.fail(old.id, "late")
        else:
            first.complete(old.id)
    assert second.jobs[new.id].to_dict() == new.to_dict()
    second.complete(new.id)
    assert first.snapshot() == {}


@pytest.mark.parametrize("operation", ["complete", "fail"])
def test_postgres_failed_status_write_preserves_running_job(queue_dsn, monkeypatch, operation):
    queue = PostgresQueue(queue_dsn, uuid4().hex, require_safe_role=False)
    queue.enqueue("work", {})
    job = queue.lease()
    before = job.to_dict()

    def unavailable():
        raise ConnectionError("database unavailable")

    with monkeypatch.context() as outage:
        queue.close()
        outage.setattr(queue, "_new_connection", unavailable)
        with pytest.raises(ConnectionError, match="database unavailable"):
            if operation == "complete":
                queue.complete(job.id)
            else:
                queue.fail(job.id, "handler failed")
    assert job.to_dict() == queue.jobs[job.id].to_dict() == before
    queue.complete(job.id)
    assert job.status == "complete" and queue.snapshot() == {}


def test_durable_lease_uses_updated_priorities_and_old_format_inserts(durable_pair):
    writer, reader = durable_pair
    original = writer.enqueue("work", {"write_priority": {"score": 0.01}})
    normal = writer.enqueue("work", {"write_priority": {"score": 0.75}})
    edited = json.dumps({"write_priority": {"score": "0.9_5"}})
    legacy = str(uuid4())
    old_payload = json.dumps({"write_priority": {"score": 1}})
    if isinstance(writer, SqliteQueue):
        writer._conn.execute("UPDATE runtime_jobs SET payload = ? WHERE id = ?", (edited, original.id))
        writer._conn.execute("INSERT INTO runtime_jobs(id, tenant_id, kind, payload, created_at, updated_at) "
                             "VALUES (?, ?, 'work', ?, '2026-02-01T00:00:00Z', '2026-02-01T00:00:00Z')",
                             (legacy, writer.tenant_id, old_payload))
    else:
        with writer.connect() as conn:
            conn.execute("UPDATE runtime_jobs SET payload = %s WHERE id = %s", (edited, original.id))
            conn.execute("INSERT INTO runtime_jobs(id, tenant_id, kind, payload) VALUES (%s, %s, 'work', %s)",
                         (legacy, writer._tenant_db_id(), old_payload))
    assert [reader.lease().id for _ in range(3)] == [legacy, original.id, normal.id]


def test_postgres_claim_does_not_sort_the_backlog(queue_dsn, monkeypatch):
    import psycopg

    queue = PostgresQueue(queue_dsn, uuid4().hex, require_safe_role=False)
    winner = queue.enqueue("work", {"write_priority": {"score": 0.99}})
    # Exercise the real claim query on the queue-only PostgreSQL schema.
    with queue.connect() as conn:
        conn.execute("""INSERT INTO runtime_jobs(tenant_id, kind, payload)
                         SELECT %s, 'work', jsonb_build_object('i', n) FROM generate_series(1, 600) n""",
                     (queue._tenant_db_id(),))
    def pending_versions():
        with queue.connect() as conn:
            return dict(conn.execute("SELECT id, xmin::text FROM runtime_jobs WHERE tenant_id = %s AND id != %s",
                                     (queue._tenant_db_id(), winner.id)))

    before = pending_versions()
    plans = []

    class InspectClaims(psycopg.Cursor):
        def execute(self, query, params=None, **kwargs):
            if "SKIP LOCKED" in str(query) and "ORDER BY" in str(query):
                super().execute("SET LOCAL enable_seqscan = off")
                super().execute("EXPLAIN (FORMAT JSON) " + query, params)
                plans.append(json.dumps(self.fetchone()))
            return super().execute(query, params, **kwargs)

    queue.close()
    connect = queue._new_connection

    def inspecting():
        conn = connect()
        conn.cursor_factory = InspectClaims
        return conn

    monkeypatch.setattr(queue, "_new_connection", inspecting)
    assert queue.lease().id == winner.id
    assert pending_versions() == before
    assert plans and all("Sort" not in plan and "Index Scan" in plan for plan in plans)


@pytest.mark.parametrize("reuse", [True, False])
def test_queue_connection_reuse_is_bounded_and_closes_at_shutdown(queue_dsn, reuse, monkeypatch):
    import psycopg

    monkeypatch.setenv("MNEMOSYNE_PG_CONN_REUSE", str(int(reuse)))
    real_connect = psycopg.connect
    opened = []

    def track(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(psycopg, "connect", track)
    queue = PostgresQueue(queue_dsn, uuid4().hex, require_safe_role=False)
    queued = queue.enqueue("job", {"answer": 42})
    assert queue.lease().id == queued.id
    queue.fail(queued.id, "transient")
    assert queue.lease().attempts == 2
    queue.complete(queued.id)
    assert queue.snapshot() == {}
    assert len(opened) == (1 if reuse else 7)
    assert sum(not c.closed for c in opened) == int(reuse)
    if reuse:
        queue.close()
        assert all(c.closed for c in opened)
        assert queue.snapshot() == {} and len(opened) == 2
        queue.close()
