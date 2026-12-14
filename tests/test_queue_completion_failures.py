"""Failed result persistence must not strand durable jobs in running state."""

import sqlite3

import pytest

from mnemosyne.queue import QueueWorker, SqliteQueue


def test_worker_records_type_errors_and_exhausts_attempts(tmp_path):
    queue = SqliteQueue(tmp_path, "tenant")
    try:
        queued = queue.enqueue("result", {}, max_attempts=2)
        def handler(payload):
            raise TypeError("handler input is not serializable")

        worker = QueueWorker(queue, {"result": handler})

        first = worker.run_once()
        assert first.id == queued.id
        assert first.status == "retry"
        assert queue.jobs[queued.id].status == "retry"
        assert queue.jobs[queued.id].attempts == 1
        assert "serializable" in queue.jobs[queued.id].last_error

        second = worker.run_once()
        assert second.status == "dead"
        assert queue.jobs[queued.id].status == "dead"
        assert queue.jobs[queued.id].attempts == 2
        assert worker.run_once() is None
    finally:
        queue.close()


def test_completed_job_leaves_the_queue_with_its_result(tmp_path):
    queue = SqliteQueue(tmp_path, "tenant")
    try:
        legacy = queue.enqueue("result", {})
        queue._conn.execute(  # a row finished by an older version, result kept
            "UPDATE runtime_jobs SET status = 'complete', result = '\"forgotten text\"' WHERE id = ?", (legacy.id,))
        queued = queue.enqueue("result", {})
        leased = queue.lease()
        leased.result = {"answer": 42}
        queue.complete(queued.id)
        assert leased.status == "complete" and leased.result == {"answer": 42}
        assert queue.list_jobs() == []
    finally:
        queue.close()


def test_expired_lease_is_handed_out_again_or_ends_dead(tmp_path):
    queue = SqliteQueue(tmp_path, "tenant")
    try:
        retried = queue.enqueue("result", {})
        exhausted = queue.enqueue("result", {}, max_attempts=1)
        assert queue.lease() and queue.lease()  # both workers die mid-job
        assert queue.lease() is None  # a fresh lease is not reclaimed
        queue._conn.execute("UPDATE runtime_jobs SET updated_at = '2000-01-01T00:00:00Z'")
        again = queue.lease()
        assert (again.id, again.attempts) == (retried.id, 2)
        assert queue.lease() is None
        assert queue.jobs[exhausted.id].status == "dead"
    finally:
        queue.close()


def test_sqlite_failed_failure_write_preserves_lease(tmp_path):
    queue = SqliteQueue(tmp_path, "tenant")
    try:
        queued = queue.enqueue("result", {})
        leased = queue.lease()
        leased.result = {"answer": 42}
        # Exercise a real aborted write, without replacing queue methods.
        queue._conn.execute(
            "CREATE TEMP TRIGGER fail_status_write BEFORE UPDATE ON runtime_jobs "
            "BEGIN SELECT RAISE(ABORT, 'write rejected'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="write rejected"):
            queue.fail(queued.id, "handler failed")
        assert leased.status == "running"
        assert queue.jobs[queued.id].status == "running"

        queue._conn.execute("DROP TRIGGER fail_status_write")
        queue.complete(queued.id)
        assert leased.status == "complete"
        assert queued.id not in queue.jobs
    finally:
        queue.close()


def test_worker_does_not_retry_after_ambiguous_completion_acknowledgment(tmp_path, monkeypatch):
    queue = SqliteQueue(tmp_path, "tenant")
    try:
        queued = queue.enqueue("result", {})
        complete = queue.complete

        def lost_acknowledgment(job_id):
            complete(job_id)
            raise ConnectionError("completion acknowledgment lost")

        monkeypatch.setattr(queue, "complete", lost_acknowledgment)
        worker = QueueWorker(queue, {"result": lambda payload: {"answer": 42}})
        with pytest.raises(ConnectionError, match="acknowledgment lost"):
            worker.run_once()
        assert queued.id not in queue.jobs
        assert queue.lease() is None
    finally:
        queue.close()


def test_sqlite_lease_only_decodes_winner_and_does_not_scan_backlog(tmp_path, monkeypatch):
    import json

    queue = SqliteQueue(tmp_path, "tenant")
    for i in range(320):
        queue.enqueue("noise" if i % 2 else "work", {"write_priority": {"score": i / 500}})
    winner = queue.enqueue("work", {"write_priority": {"effective_score": "0.9"}})
    queue.enqueue("noise", {"write_priority": {"score": 1}})
    loads = json.loads
    decoded = 0

    def counted(*args, **kwargs):
        nonlocal decoded
        decoded += 1
        return loads(*args, **kwargs)

    steps = 0

    def tick():
        nonlocal steps
        steps += 1
        return 0

    try:
        monkeypatch.setattr(json, "loads", counted)
        queue._conn.set_progress_handler(tick, 100)
        lease = queue.lease("work")
        assert lease.id == winner.id
        queue.complete(lease.id)
        assert decoded <= 2, "only the winner's payload and optional result are needed"
        assert steps < 10, "claim and completion should use indexed lookups"
    finally:
        queue.close()


def test_legacy_claim_only_changes_winner_and_reuses_order_until_an_edit(tmp_path, monkeypatch):
    import json

    queue = SqliteQueue(tmp_path, "tenant")
    peer = SqliteQueue(tmp_path, "tenant")
    conn = queue._conn
    try:
        with conn:
            conn.execute("BEGIN")
            conn.executemany("""
                INSERT INTO runtime_jobs(id, tenant_id, kind, payload, created_at, updated_at)
                VALUES (?, 'tenant', 'work', ?, '2026-02-01T00:00:00Z', '2026-02-01T00:00:00Z')
            """, ((str(i), json.dumps({"write_priority": {"score": i / 500}})) for i in range(320)))
        changes = conn.total_changes
        winner = queue.lease("work")
        assert winner.id == "319" and conn.total_changes == changes + 1
        queue.complete(winner.id)
        reads = 0
        loads = json.loads

        def counted(*args, **kwargs):
            nonlocal reads
            reads += 1
            return loads(*args, **kwargs)

        monkeypatch.setattr(json, "loads", counted)
        assert queue.lease("work").id == "318" and reads <= 2
        for writer, job_id in [(peer, "0"), (queue, "1")]:
            writer._conn.execute("UPDATE runtime_jobs SET payload = ? WHERE id = ?",
                                 (json.dumps({"write_priority": {"score": "0.99"}}), job_id))
            assert queue.lease("work").id == job_id
        retry = queue.enqueue("work", {"write_priority": {"score": 1}})
        assert queue.lease().id == retry.id
        queue.fail(retry.id, "reschedule")
        assert queue.lease("work").id == retry.id
    finally:
        peer.close()
        queue.close()


def test_sqlite_lease_age_respects_offsets_on_older_attempts(tmp_path):
    from datetime import UTC, datetime, timedelta, timezone

    now = datetime.now(UTC)
    queue = SqliteQueue(tmp_path, "tenant")
    try:
        fresh, expired = [queue.enqueue("work", {}) for _ in range(2)]
        for job, age, offset in [(fresh, 0, -12), (expired, 2, 14)]:
            at = (now - timedelta(hours=age)).astimezone(timezone(timedelta(hours=offset)))
            queue._conn.execute("UPDATE runtime_jobs SET status='running', attempts=1, updated_at=? WHERE id=?",
                                (at.isoformat(), job.id))
        assert queue.lease().id == expired.id
        assert queue.jobs[fresh.id].attempts == 1
        assert queue.lease() is None
    finally:
        queue.close()


def test_legacy_priority_survives_failed_claim_commit_and_another_kind(tmp_path):
    queue = SqliteQueue(tmp_path, "tenant")
    db = queue._conn
    try:
        first, second, third = [queue.enqueue("work", {}) for _ in range(3)]
        db.execute("UPDATE runtime_jobs SET lease_priority=NULL")
        db.executescript("""
            CREATE TABLE receipt(id INTEGER REFERENCES missing_receipts(id) DEFERRABLE INITIALLY DEFERRED);
            CREATE TABLE missing_receipts(id INTEGER PRIMARY KEY);
            CREATE TRIGGER bad_claim AFTER UPDATE OF status ON runtime_jobs
            BEGIN INSERT INTO receipt VALUES(1); END;
        """)
        with pytest.raises(sqlite3.IntegrityError):
            queue.lease("work")
        db.execute("DROP TRIGGER bad_claim")
        assert queue.lease("work").id == first.id
        db.execute("UPDATE runtime_jobs SET status='dead' WHERE id=?", (second.id,))
        other = queue.enqueue("other", {})
        assert queue.lease("other").id == other.id
        assert queue.lease("work").id == third.id
        assert queue.lease("work") is None
    finally:
        queue.close()


def test_legacy_queue_upgrade_preserves_timestamp_order_and_cross_worker_retry(tmp_path):
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            CREATE TABLE runtime_jobs (
              id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, payload TEXT, status TEXT DEFAULT 'queued',
              attempts INTEGER DEFAULT 0, max_attempts INTEGER DEFAULT 3, last_error TEXT, result TEXT,
              created_at TEXT, updated_at TEXT
            );
            INSERT INTO runtime_jobs(id, tenant_id, kind, payload, created_at, updated_at) VALUES
              ('a','scope','work','{}','2026-05-02T00:00:00.000001Z','2026-05-02T00:00:00Z'),
              ('b','scope','work','{}','2026-05-02T00:00:00Z','2026-05-02T00:00:00Z'),
              ('c','scope','work','{}','2026-05-02T01:30:00+02:00','2026-05-02T00:00:00Z');
        """)
    conn.close()
    first = SqliteQueue(tmp_path, "scope", db_path=db)
    try:
        assert first.lease().id == "c"
        first.fail("c", "retry")
    finally:
        first.close()
    reopened = SqliteQueue(tmp_path, "scope", db_path=db)
    try:
        assert [(job.id, job.attempts) for job in QueueWorker(reopened, {"work": lambda _: None}).drain()] == [
            ("c", 2), ("b", 1), ("a", 1),
        ]
        assert reopened.snapshot() == {}
    finally:
        reopened.close()


def test_reopening_local_queue_recovers_expired_attempts_without_stealing_fresh_work():
    from datetime import timedelta

    from mnemosyne.queue import InProcessQueue

    queue = InProcessQueue()
    for limit in (2, 1, 3):
        queue.enqueue("work", {}, max_attempts=limit)
    retry, exhausted, fresh = [queue.lease() for _ in range(3)]
    retry.updated_at -= timedelta(hours=2)
    exhausted.updated_at -= timedelta(hours=2)
    restarted = InProcessQueue.from_dict(queue.to_dict())
    assert restarted.snapshot() == {"retry": 1, "dead": 1, "running": 1}
    assert restarted.jobs[exhausted.id].last_error.startswith("lease expired")
    assert restarted.jobs[fresh.id].to_dict() == fresh.to_dict()
    picked = restarted.lease()
    assert picked.id == retry.id and picked.attempts == 2
    assert restarted.lease() is None


def test_in_memory_order_preserves_same_tick_ties_mutations_and_cleans_duplicates():
    from mnemosyne.queue import InProcessQueue

    queue = InProcessQueue()
    a, b, c = [queue.enqueue("work", {"write_priority": {"score": 0}}) for _ in range(3)]
    a.created_at = b.created_at = c.created_at
    encoded = queue.to_dict()
    encoded["order"] = [a.id, "missing", b.id, a.id]
    restored = InProcessQueue.from_dict(encoded)
    assert restored.to_dict()["order"] == [a.id, b.id, c.id]
    restored.jobs[c.id].payload["write_priority"]["score"] = 1
    assert [restored.lease().id for _ in range(3)] == [c.id, a.id, b.id]
    assert restored.lease() is None


def test_sqlite_queue_will_not_change_a_store_from_a_newer_release(tmp_path):
    from mnemosyne.sqlite_schema import SCHEMA_VERSION

    db = tmp_path / "future.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION + 1),))
    original = db.read_bytes()
    with pytest.raises(RuntimeError, match="newer"):
        SqliteQueue(tmp_path, "tenant", db_path=db)
    assert db.read_bytes() == original
    assert conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall() == [("meta",)]
    conn.close()


def test_current_sqlite_queue_can_reopen_while_another_writer_is_active(tmp_path, monkeypatch):
    from mnemosyne import queue

    writer = SqliteQueue(tmp_path, "tenant")
    original = queue.configure_connection

    def configure(conn):
        original(conn)
        conn.execute("PRAGMA busy_timeout=5")

    monkeypatch.setattr(queue, "configure_connection", configure)
    try:
        writer.enqueue("work", {})
        writer._conn.execute("BEGIN IMMEDIATE")
        reader = SqliteQueue(tmp_path, "tenant")
        try:
            assert reader.snapshot() == {"queued": 1}
        finally:
            reader.close()
    finally:
        writer.close()
