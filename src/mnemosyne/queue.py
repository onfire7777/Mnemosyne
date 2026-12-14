"""In-process durable-shape queue used by local-first runtime jobs."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import zip_longest
from pathlib import Path
from typing import Any, Callable

from mnemosyne.ids import new_id
from mnemosyne.journal import safe_tenant_filename
from mnemosyne.models import dt_to_json, record_dict
from mnemosyne.postgres_security import (
    TENANT_POLICY_PRESENT, _PostgresConnections, bind_tenant, enforce_runtime_tenant_policy, postgres_safe_role_required,
)
from mnemosyne.sqlite_schema import ENSURE_STATEMENTS, check_schema_version, configure_connection

# shortcut: no heartbeat, a job that really runs >1h is handed out twice; add a heartbeat if jobs get that long
_LEASE_TIMEOUT = timedelta(hours=1)


@dataclass(slots=True)
class QueueJob:
    kind: str
    payload: dict[str, Any]
    max_attempts: int = 3
    id: str = field(default_factory=new_id)
    status: str = "queued"
    attempts: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_error: str | None = None
    result: Any | None = None

    def to_dict(self) -> dict[str, Any]:
        return record_dict(self, created_at=self.created_at.astimezone(UTC).isoformat(),
                           updated_at=self.updated_at.astimezone(UTC).isoformat())

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "QueueJob":
        copy = dict(data)
        copy["created_at"] = _parse_dt(copy.get("created_at"))
        copy["updated_at"] = _parse_dt(copy.get("updated_at"))
        return cls(**copy)


class InProcessQueue:
    """Small queue with the same lifecycle as a production worker queue."""

    def __init__(self) -> None:
        self._order: dict[str, None] = {}
        self.jobs: dict[str, QueueJob] = {}

    def enqueue(self, kind: str, payload: dict[str, Any], max_attempts: int = 3) -> QueueJob:
        job = QueueJob(kind=kind, payload=dict(payload), max_attempts=max_attempts)
        self.jobs[job.id] = job
        self._order[job.id] = None
        return job

    def lease(self, kind: str | None = None) -> QueueJob | None:
        best, score = None, -1.0
        for job_id in self._order:
            job = self.jobs[job_id]
            if job.status not in {"queued", "retry"} or (kind and job.kind != kind):
                continue
            priority = _job_priority(job)
            # Equal priority and creation time retain insertion order, including after restore.
            if priority > score or (priority == score and job.created_at < best.created_at):
                best, score = job, priority
        if best is None:
            return None
        job = best
        del self._order[job.id]
        job.status = "running"
        job.attempts += 1
        job.updated_at = datetime.now(UTC)
        return job

    def complete(self, job_id: str) -> None:
        job = self.jobs[job_id]
        self._order.pop(job_id, None)
        job.status = "complete"
        job.updated_at = datetime.now(UTC)

    def fail(self, job_id: str, error: str) -> None:
        job = self.jobs[job_id]
        job.last_error = error
        job.updated_at = datetime.now(UTC)
        if job.attempts >= job.max_attempts:
            job.status = "dead"
            self._order.pop(job_id, None)
        else:
            job.status = "retry"
            self._order[job_id] = None

    def snapshot(self) -> dict[str, int]:
        counts: Counter[str] = Counter(job.status for job in self.jobs.values())
        return dict(counts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "order": list(self._order),
            # A finished job leaves the durable queue: its result quotes evidence that may later be forgotten.
            "jobs": [job.to_dict() for job in self.jobs.values() if job.status != "complete"],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "InProcessQueue":
        queue = cls()
        if not data:
            return queue
        queue.jobs = {job.id: job for job in (QueueJob.from_dict(row) for row in data.get("jobs", []))}
        now = datetime.now(UTC)
        for job in queue.jobs.values():
            if job.status == "running" and now - job.updated_at > _LEASE_TIMEOUT:
                job.status = "dead" if job.attempts >= job.max_attempts else "retry"
                job.last_error = "lease expired: worker died mid-job"
                job.updated_at = now
        ready = {job.id: None for job in queue.jobs.values() if job.status in {"queued", "retry"}}
        queue._order = dict.fromkeys(key for key in data.get("order", ()) if key in ready)
        queue._order.update(ready)
        return queue

    def matches(self, saved: dict[str, Any]) -> bool:
        """Compare live jobs without deep-copying every nested payload on a read-only call."""
        if list(self._order) != saved.get("order"):
            return False
        live = (job for job in self.jobs.values() if job.status != "complete")
        return all(job is not None and row is not None and job == QueueJob.from_dict(row)
                   for job, row in zip_longest(live, saved.get("jobs", ())))


class PostgresQueueUnavailableError(RuntimeError):
    """Raised when the optional Postgres queue dependency is not installed."""


class _DurableQueue:
    """A lease belongs to one attempt. A delayed handler cannot finish the next attempt."""

    _leased: dict[str, QueueJob]

    @property
    def jobs(self) -> dict[str, QueueJob]:
        return {job.id: job for job in self.list_jobs()}

    def snapshot(self) -> dict[str, int]:
        with self._transaction() as (execute, tenant):
            rows = execute("SELECT status, count(*) AS count FROM runtime_jobs WHERE tenant_id = ? GROUP BY status",
                           (tenant,))
            return {row["status"]: int(row["count"]) for row in rows}

    def list_jobs(self) -> list[QueueJob]:
        with self._transaction() as (execute, tenant):
            rows = execute("SELECT * FROM runtime_jobs WHERE tenant_id = ? ORDER BY created_at, id", (tenant,))
            return [_job_from_row(row) for row in rows]

    def complete(self, job_id: str | QueueJob) -> None:
        self._finish(job_id, None)

    def fail(self, job_id: str | QueueJob, error: str) -> None:
        self._finish(job_id, error)

    def _finish(self, lease: str | QueueJob, error: str | None) -> None:
        job = lease if isinstance(lease, QueueJob) else self._leased.get(lease)
        now = datetime.now(UTC)
        # An explicit id may cancel or reschedule a waiting job. Only its worker may finish a running one.
        guard = " WHERE tenant_id = ? AND id = ?"
        with self._transaction(write=True, acknowledge=job is not None) as (execute, tenant):
            if job is None:
                guard += " AND status IN ('queued','retry','dead')"
                params = (tenant, lease)
            else:
                guard += " AND status = 'running' AND attempts = ? AND updated_at = ?"
                params = (tenant, job.id, job.attempts, dt_to_json(job.updated_at))
            if error is None:
                updated = execute("DELETE FROM runtime_jobs" + guard, params).rowcount
                # Older versions retained completed rows, including quotes from forgotten evidence.
                execute("DELETE FROM runtime_jobs WHERE tenant_id = ? AND status = 'complete'", (tenant,))
            else:
                updated = execute("UPDATE runtime_jobs SET status = CASE WHEN attempts >= max_attempts "
                                  "THEN 'dead' ELSE 'retry' END, last_error = ?, updated_at = ?" + guard,
                                  (error, dt_to_json(now), *params)).rowcount
        if job is None:
            return
        if self._leased.get(job.id) is job:
            self._leased.pop(job.id)
        if not updated:
            raise RuntimeError("queue lease is no longer current")
        job.status = "complete" if error is None else "dead" if job.attempts >= job.max_attempts else "retry"
        job.updated_at = now
        if error is not None:
            job.last_error = error


class PostgresQueue(_DurableQueue, _PostgresConnections):
    """Tenant-scoped durable queue backed by PostgreSQL row leasing."""

    def __init__(self, dsn: str, tenant_id: str, require_safe_role: bool | None = None):
        self.dsn = dsn
        self.tenant_id = tenant_id
        self.require_safe_role = (
            postgres_safe_role_required() if require_safe_role is None else bool(require_safe_role)
        )
        self._psycopg, self._jsonb, self._dict_row = _require_psycopg_queue()
        self._leased: dict[str, QueueJob] = {}
        self._init_pool()
        self.ensure_schema()

    @contextmanager
    def _transaction(self, *, write: bool = False, acknowledge: bool = False):
        with self._session() as conn, conn.cursor(row_factory=self._dict_row) as cur:
            tenant = bind_tenant(cur, self.tenant_id, self._tenant_db_id(), create=True)
            yield lambda sql, args: cur.execute(sql.replace("?", "%s"), args), tenant

    def ensure_schema(self) -> None:
        with self._session() as conn, conn.cursor() as cur:
            cur.execute(f"""SELECT {TENANT_POLICY_PRESENT}, (
                to_regclass('runtime_jobs_tenant_status_kind_idx') IS NOT NULL
                AND to_regclass('runtime_jobs_priority') IS NOT NULL
                AND to_regclass('runtime_jobs_kind_priority') IS NOT NULL
                AND to_regprocedure('mnemosyne_job_priority(jsonb)') IS NOT NULL
            )""", ("runtime_jobs", "runtime_jobs_tenant_isolation"))
            policy_ready, indexed = cur.fetchone()
            if not indexed:
                # The queue can run without the rest of sql/schema.sql or pgvector.
                cur.execute("SELECT pg_advisory_xact_lock(hashtext('mnemosyne.runtime_jobs'))")
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS runtime_jobs (
                      id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                      tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                      kind TEXT NOT NULL,
                      payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                      status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'retry', 'complete', 'dead')),
                      attempts INT NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                      max_attempts INT NOT NULL DEFAULT 3 CHECK (max_attempts > 0),
                      last_error TEXT,
                      result JSONB,
                      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                      updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                    );

                    CREATE INDEX IF NOT EXISTS runtime_jobs_tenant_status_kind_idx
                      ON runtime_jobs(tenant_id, status, kind, created_at);
                    -- Explicit JSON null must not fall through to score. Keep parity with _job_priority.
                    CREATE OR REPLACE FUNCTION mnemosyne_job_priority(body JSONB) RETURNS DOUBLE PRECISION
                    LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE SET search_path = pg_catalog AS $$
                    DECLARE
                      v JSONB := COALESCE(body #> '{write_priority,effective_score}', body #> '{write_priority,score}');
                      s TEXT := v #>> '{}';
                      score DOUBLE PRECISION;
                    BEGIN
                      IF v = 'true'::jsonb THEN RETURN 1; END IF;
                      IF s IS NULL OR s ~* '^[[:space:]]*[+-]?0[xob]' THEN RETURN 0; END IF;
                      IF NOT pg_input_is_valid(s, 'double precision') THEN
                        IF NOT pg_input_is_valid(s, 'numeric') THEN RETURN 0; END IF;
                        s := GREATEST(0, LEAST(1, s::numeric))::text;
                        IF NOT pg_input_is_valid(s, 'double precision') THEN RETURN 0; END IF;
                      END IF;
                      score := s::double precision;
                      RETURN CASE WHEN score = 'NaN'::float8 THEN 0 ELSE GREATEST(0, LEAST(1, score)) END;
                    END;
                    $$;
                    CREATE INDEX IF NOT EXISTS runtime_jobs_priority
                      ON runtime_jobs(tenant_id, mnemosyne_job_priority(payload) DESC, created_at, id) WHERE status IN ('queued','retry');
                    CREATE INDEX IF NOT EXISTS runtime_jobs_kind_priority
                      ON runtime_jobs(tenant_id, kind, mnemosyne_job_priority(payload) DESC, created_at, id) WHERE status IN ('queued','retry');
                """)
            if not policy_ready:
                enforce_runtime_tenant_policy(cur, "runtime_jobs")

    def enqueue(self, kind: str, payload: dict[str, Any], max_attempts: int = 3) -> QueueJob:
        job = QueueJob(kind=kind, payload=dict(payload), max_attempts=max_attempts)
        with self._transaction(write=True) as (execute, tenant):
            row = execute("""INSERT INTO runtime_jobs(id, tenant_id, kind, payload, max_attempts, created_at,
                                                      updated_at)
                             VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING *""",
                          (job.id, tenant, kind, self._jsonb(job.payload), max_attempts,
                           job.created_at, job.updated_at)).fetchone()
        return _job_from_row(row)

    def lease(self, kind: str | None = None) -> QueueJob | None:
        with self._transaction(write=True) as (execute, tenant):
            execute("""UPDATE runtime_jobs SET status = CASE WHEN attempts >= max_attempts THEN 'dead'
                         ELSE 'retry' END, last_error = 'lease expired: worker died mid-job', updated_at = now()
                       WHERE tenant_id = ? AND status = 'running' AND updated_at < now() - ?""",
                    (tenant, _LEASE_TIMEOUT))
            ready = "tenant_id = ? AND status IN ('queued','retry')" + (" AND kind = ?" if kind else "")
            args = (tenant, kind) if kind else (tenant,)
            row = execute(f"""WITH next_job AS (
                                SELECT id FROM runtime_jobs WHERE {ready}
                                ORDER BY mnemosyne_job_priority(payload) DESC, created_at, id
                                LIMIT 1 FOR UPDATE SKIP LOCKED
                              )
                              UPDATE runtime_jobs AS j SET status = 'running', attempts = j.attempts + 1,
                                  updated_at = now()
                              FROM next_job n WHERE j.id = n.id AND j.tenant_id = ? RETURNING j.*""",
                          (*args, tenant)).fetchone()
        if row is None:
            return None
        job = _job_from_row(row)
        self._leased[job.id] = job
        return job

    def _tenant_db_id(self) -> str:
        from .ids import stable_uuid

        return stable_uuid("tenant", self.tenant_id)


class SqliteQueue(_DurableQueue):
    """A BEGIN IMMEDIATE transaction serializes claims across SQLite connections."""

    def __init__(self, root_dir: str | Path, tenant_id: str, *, db_path: str | Path | None = None):
        self.tenant_id = tenant_id
        if db_path is not None:
            self._path = Path(db_path).expanduser()
            self._path.parent.mkdir(parents=True, exist_ok=True)
        else:
            root = Path(root_dir).expanduser()
            root.mkdir(parents=True, exist_ok=True)
            self._path = root / safe_tenant_filename(tenant_id, ".db")
        existed = self._path.exists()
        self._lock = threading.RLock()
        self._legacy: list[tuple[float, str, str]] = []
        self._legacy_changes = -1
        self._conn = sqlite3.connect(self._path, check_same_thread=False, isolation_level=None)
        try:
            self._conn.row_factory = sqlite3.Row
            configure_connection(self._conn)
            self._conn.create_function("job_priority", 1, lambda text: _payload_priority(json.loads(text or "{}")))
            self._conn.create_function("job_time", 1, lambda text: _parse_dt(text).isoformat())
            self.ensure_schema()
            if not existed:
                self._path.chmod(0o600)
        except BaseException:
            self._conn.close()
            raise
        self._leased: dict[str, QueueJob] = {}

    def ensure_schema(self) -> None:
        """Upgrade old queues without deserializing their backlog at open."""
        check_schema_version(self._conn)
        version = self._conn.execute("PRAGMA schema_version").fetchone()[0]
        if self._conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'").fetchone():
            stamp = self._conn.execute("SELECT value FROM meta WHERE key = 'queue_schema_stamp'").fetchone()
            if stamp and stamp[0] == f"1:{version}":
                return
        with self._transaction(write=True) as (execute, _):
            for statement in ENSURE_STATEMENTS:
                execute(statement)
            columns = {row[1] for row in execute("PRAGMA table_info(runtime_jobs)")}
            if "lease_priority" not in columns:
                execute("ALTER TABLE runtime_jobs ADD COLUMN lease_priority REAL")
            if "lease_created_at" not in columns:
                execute("ALTER TABLE runtime_jobs ADD COLUMN lease_created_at TEXT")
            # Normalized UTC time preserves ordering for old offsets and exact seconds.
            for suffix, keys in (("", "tenant_id"), ("_kind", "tenant_id, kind")):
                execute(f"CREATE INDEX IF NOT EXISTS runtime_jobs_ready{suffix} ON runtime_jobs "
                        f"({keys}, lease_priority DESC, lease_created_at, id) WHERE status IN ('queued','retry')")
            execute("""CREATE TRIGGER IF NOT EXISTS runtime_jobs_reset_order
                       AFTER UPDATE OF payload, created_at ON runtime_jobs BEGIN
                         UPDATE runtime_jobs SET lease_priority = NULL WHERE id = NEW.id;
                       END""")
            version = execute("PRAGMA schema_version").fetchone()[0]
            execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('queue_schema_stamp', ?)", (f"1:{version}",))

    def enqueue(self, kind: str, payload: dict[str, Any], max_attempts: int = 3) -> QueueJob:
        job = QueueJob(kind=kind, payload=dict(payload), max_attempts=max_attempts)
        with self._lock:
            self._conn.execute(
                """INSERT INTO runtime_jobs(id, tenant_id, kind, payload, max_attempts, created_at, updated_at,
                                            lease_priority, lease_created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (job.id, self.tenant_id, kind, json.dumps(job.payload, sort_keys=True), max_attempts,
                 dt_to_json(job.created_at), dt_to_json(job.updated_at), _job_priority(job), job.created_at.isoformat()),
            )
        return job

    def lease(self, kind: str | None = None) -> QueueJob | None:
        with self._transaction(write=True) as (execute, tenant):
            now = datetime.now(UTC)
            execute("UPDATE runtime_jobs SET status = CASE WHEN attempts >= max_attempts THEN 'dead' "
                    "ELSE 'retry' END, last_error = 'lease expired: worker died mid-job', updated_at = ? "
                    "WHERE tenant_id = ? AND status = 'running' AND job_time(updated_at) < ?",
                    (dt_to_json(now), tenant, (now - _LEASE_TIMEOUT).isoformat()))
            ready = "tenant_id = ? AND status IN ('queued','retry')" + (" AND kind = ?" if kind else "")
            args = (tenant, kind) if kind else (tenant,)
            row = execute(f"SELECT * FROM runtime_jobs WHERE {ready} AND lease_priority IS NOT NULL "
                          "ORDER BY lease_priority DESC, lease_created_at, id LIMIT 1", args).fetchone()
            old = f"FROM runtime_jobs WHERE {ready} AND lease_priority IS NULL"
            if execute(f"SELECT 1 {old} LIMIT 1", args).fetchone():
                # A bounded window of legacy keys avoids rewriting the backlog. Check both other
                # connections and this one under BEGIN IMMEDIATE before reusing even one key.
                stamp = (args, execute("PRAGMA data_version").fetchone()[0])
                if (not self._legacy or self._legacy_stamp != stamp
                        or self._legacy_changes != self._conn.total_changes):
                    keys = execute(f"SELECT -job_priority(payload), job_time(created_at), id {old} "
                                   "ORDER BY 1, 2, 3 LIMIT 256", args).fetchall()
                    self._legacy = [tuple(key) for key in reversed(keys)]
                    self._legacy_stamp = stamp
                if not row or self._legacy[-1] < (-row["lease_priority"], row["lease_created_at"], row["id"]):
                    row = execute("SELECT * FROM runtime_jobs WHERE tenant_id = ? AND id = ?",
                                  (tenant, self._legacy[-1][2])).fetchone()
            else:
                self._legacy.clear()
            if not row:
                return None
            job = _job_from_row(row)
            execute("UPDATE runtime_jobs SET status = 'running', attempts = attempts + 1, "
                    "lease_priority = ?, lease_created_at = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
                    (_job_priority(job), job.created_at.isoformat(), dt_to_json(now), job.id, tenant))
            if self._legacy:
                if row["lease_priority"] is None:
                    self._legacy.pop()
                self._legacy_changes = self._conn.total_changes
        job.status = "running"
        job.attempts += 1
        job.updated_at = now
        self._leased[job.id] = job
        return job

    @contextmanager
    def _transaction(self, *, write: bool = False, acknowledge: bool = False):
        with self._lock:
            try:
                with self._conn:
                    if write:
                        self._conn.execute("BEGIN IMMEDIATE")
                    keep = acknowledge and self._legacy and self._legacy_changes == self._conn.total_changes
                    yield self._conn.execute, self.tenant_id
                    if keep:
                        self._legacy_changes = self._conn.total_changes
            except BaseException:
                # total_changes counts rolled-back writes too, including failures at commit.
                self._legacy.clear()
                raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class QueueWorker:
    def __init__(
        self,
        queue: InProcessQueue | PostgresQueue | SqliteQueue,
        handlers: dict[str, Callable[[dict[str, Any]], Any]],
        metrics: Any | None = None,
    ):
        self.queue = queue
        self.handlers = handlers
        self.metrics = metrics

    def run_once(self, kind: str | None = None) -> QueueJob | None:
        job = self.queue.lease(kind)
        if not job:
            return None
        self._metric(f"queue.job.{job.kind}.started")
        # Retain the exact attempt even if a long-running handler overlaps a retry on this queue.
        lease = job if isinstance(self.queue, _DurableQueue) else job.id
        handler = self.handlers.get(job.kind)
        if not handler:
            self.queue.fail(lease, f"no handler for job kind {job.kind}")
            self._metric(f"queue.job.{job.kind}.failed")
            return job
        try:
            result = handler(job.payload)
            job.result = result.to_dict() if hasattr(result, "to_dict") else result
        except Exception as exc:  # noqa: BLE001 - worker queue must record arbitrary job errors.
            self.queue.fail(lease, str(exc))
            self._metric(f"queue.job.{job.kind}.failed")
        else:
            try:
                self.queue.complete(lease)
            except (TypeError, ValueError) as exc:
                # Invalid result serialization is a definite failed write.
                # Operational errors may follow a committed write: propagate
                # them instead of replaying a handler with side effects.
                self.queue.fail(lease, str(exc))
                self._metric(f"queue.job.{job.kind}.failed")
            else:
                self._metric(f"queue.job.{job.kind}.complete")
        return job

    def drain(self, limit: int = 10, kind: str | None = None) -> list[QueueJob]:
        completed: list[QueueJob] = []
        for _ in range(max(limit, 0)):
            job = self.run_once(kind)
            if job is None:
                break
            completed.append(job)
        return completed

    def _metric(self, name: str) -> None:
        if self.metrics and hasattr(self.metrics, "increment"):
            self.metrics.increment(name)


def _parse_dt(value: str | datetime | None) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if not value:
        return datetime.now(UTC)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _job_priority(job: QueueJob) -> float:
    return _payload_priority(job.payload)


def _payload_priority(payload: Any) -> float:
    write_priority = payload.get("write_priority") if isinstance(payload, dict) else None
    if not isinstance(write_priority, dict):
        return 0.0
    value = write_priority.get("effective_score", write_priority.get("score", 0.0))
    if type(value) is float and 0.0 <= value <= 1.0:
        return value
    if isinstance(value, int):
        return float(value > 0)
    try:
        score = float(value)
    except (TypeError, ValueError):
        return 0.0
    if score != score:
        return 0.0
    return max(0.0, min(1.0, score))


def _require_psycopg_queue() -> tuple[Any, Any, Any]:
    try:
        import psycopg  # type: ignore[import-not-found]
        from psycopg.rows import dict_row  # type: ignore[import-not-found]
        from psycopg.types.json import Jsonb  # type: ignore[import-not-found]
    except ModuleNotFoundError as exc:  # pragma: no cover - exercised when optional dep absent.
        raise PostgresQueueUnavailableError("Install mnemosyne-memory[postgres] to use PostgresQueue.") from exc
    return psycopg, Jsonb, dict_row


def _job_from_row(row: dict[str, Any] | sqlite3.Row) -> QueueJob:
    payload, result = row["payload"], row["result"]
    if isinstance(row, sqlite3.Row):
        payload = json.loads(payload) if payload else {}
        result = json.loads(result) if result else None
    return QueueJob(
        id=str(row["id"]), kind=row["kind"], payload=payload or {},
        max_attempts=row["max_attempts"], status=row["status"], attempts=row["attempts"],
        created_at=_parse_dt(row["created_at"]), updated_at=_parse_dt(row["updated_at"]),
        last_error=row["last_error"], result=result,
    )
