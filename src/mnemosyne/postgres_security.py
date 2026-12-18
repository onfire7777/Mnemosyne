"""Postgres production-safety checks shared by durable backends."""

from __future__ import annotations

import os
import threading
import weakref
from dataclasses import dataclass
from typing import Any


def bind_tenant(cur: Any, name: str, db_id: str | None = None, *, create: bool = False) -> str | None:
    """Bind both the registered name and storage ID in one round trip. Unregistered reads stay empty."""
    return _bind_tenant_row(cur, name, db_id, create=create)[0]


def _bind_tenant_row(cur, name, db_id=None, *, create=False, columns="", params=()):
    """Append internal catalog probes to the binding, never client-supplied SQL."""
    if db_id is None:
        from .ids import stable_uuid

        db_id = stable_uuid("tenant", name)
    if create:
        cur.execute("INSERT INTO tenants(id, name) VALUES (%s, %s) ON CONFLICT (id) DO NOTHING", (db_id, name))
    # The UUID of a named tenant is itself a valid external name. Never grant
    # access to the first tenant through that second name, even for a privileged job.
    cur.execute(f"""
        SELECT set_config('mnemosyne.tenant_id', CASE WHEN t.name = %s THEN t.id::text ELSE '' END, true),
               t.name{columns}
        FROM (VALUES (%s::uuid)) AS requested(id) LEFT JOIN tenants t USING (id)
    """, (name, *params, db_id))
    row = cur.fetchone()
    owner = row["name"] if isinstance(row, dict) else row[1]
    if owner is None and not create:
        return None, row
    if owner != name:
        raise ValueError("tenant does not match its registered name")
    return db_id, row


def env_flag(name: str, *, default: bool = False) -> bool:
    """Return a strict boolean interpretation for production env flags."""

    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def postgres_safe_role_required() -> bool:
    """Whether Postgres connections must refuse privileged runtime roles."""

    return env_flag("MNEMOSYNE_POSTGRES_REQUIRE_SAFE_ROLE", default=False)


@dataclass(frozen=True, slots=True)
class PostgresRoleSafetyReport:
    current_user: str
    rolsuper: bool
    rolbypassrls: bool


def inspect_postgres_role(conn: Any) -> PostgresRoleSafetyReport:
    """Inspect the active Postgres role for RLS-bypassing privileges."""

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT current_user, rolsuper, rolbypassrls
            FROM pg_roles
            WHERE rolname = current_user
            """
        )
        row = cur.fetchone()
    if row is None:
        raise RuntimeError("Postgres safe-role check failed: current_user is absent from pg_roles.")
    return PostgresRoleSafetyReport(
        current_user=str(row[0]),
        rolsuper=bool(row[1]),
        rolbypassrls=bool(row[2]),
    )


def assert_postgres_safe_role(conn: Any, *, surface: str = "Postgres") -> PostgresRoleSafetyReport:
    """Fail closed when a production Postgres connection can bypass RLS."""

    report = inspect_postgres_role(conn)
    if report.rolsuper or report.rolbypassrls:
        raise RuntimeError(
            f"{surface} production role must be NOSUPERUSER and NOBYPASSRLS "
            f"(current_user={report.current_user!r}, "
            f"rolsuper={report.rolsuper}, rolbypassrls={report.rolbypassrls})."
        )
    return report


# Use as a SELECT expression with (table, policy) parameters. Checking both
# expressions keeps normal startup read-only without ignoring policy drift.
TENANT_POLICY_PRESENT = """
    EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_policy p ON p.polrelid = c.oid
        WHERE c.oid = to_regclass(%s) AND c.relrowsecurity AND c.relforcerowsecurity
          AND p.polname = %s AND p.polcmd = '*'
          AND p.polpermissive AND p.polroles = ARRAY[0::oid]
          AND pg_get_expr(p.polqual, c.oid) = '(tenant_id = mnemosyne_current_tenant())'
          AND pg_get_expr(p.polwithcheck, c.oid) = '(tenant_id = mnemosyne_current_tenant())'
    )
"""


def enforce_runtime_tenant_policy(cur: Any, table: str) -> None:
    if table not in {
        "runtime_jobs", "runtime_state", "observations", "knowledge_pages",
        "evidence_segment_vectors", "graph_ppr_cache", "isotonic_calibrators",
    }:
        raise ValueError("unknown runtime table")
    cur.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    cur.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    if table in ("observations", "knowledge_pages"):
        # These tables may predate engine-managed policies. Never widen a custom one.
        cur.execute("SELECT 1 FROM pg_policy WHERE polrelid=to_regclass(%s) LIMIT 1", (table,))
        if cur.fetchone():
            cur.execute(f"SELECT 1 WHERE {TENANT_POLICY_PRESENT}", (table, table + "_tenant_isolation"))
            if cur.fetchone():
                return
            raise RuntimeError(f"Review the existing {table} tenant policy before upgrading")
    else:
        cur.execute(f"DROP POLICY IF EXISTS {table}_tenant_isolation ON {table}")
    cur.execute(f"""CREATE POLICY {table}_tenant_isolation ON {table}
                    USING (tenant_id = mnemosyne_current_tenant())
                    WITH CHECK (tenant_id = mnemosyne_current_tenant())""")


class _PooledConnection:
    """Return a committed or rolled-back physical connection to its owner."""

    def __init__(self, pool: _PostgresConnectionPool, conn: Any):
        self._pool = pool
        self._conn = conn

    def __enter__(self) -> _PooledConnection:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        conn, self._conn = self._conn, None
        try:
            if exc_type is None:
                conn.commit()
            else:
                conn.rollback()
        except Exception:
            self._pool.discard(conn)
            raise
        self._pool.release(conn)
        return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


class _PostgresConnectionPool:
    """Bounded idle connections. Each lease starts with no tenant and a checked role."""

    def __init__(
        self,
        factory: Any,
        max_idle: int = 8,
        require_safe_role: bool = False,
    ):
        self._factory = factory
        self._max_idle = max_idle
        self._require_safe_role = require_safe_role
        self._lock = threading.Lock()
        self._idle: list[Any] = []

    def acquire(self) -> _PooledConnection:
        while True:
            with self._lock:
                conn = self._idle.pop() if self._idle else None
            if conn is None:
                conn = self._factory()
                try:
                    self._clear_tenant(conn)
                    conn.commit()
                except BaseException:
                    self.discard(conn)
                    raise
                return _PooledConnection(self, conn)
            if self._reset_for_reuse(conn):
                return _PooledConnection(self, conn)
            self.discard(conn)

    @staticmethod
    def _clear_tenant(conn: Any) -> None:
        with conn.cursor() as cur:
            # One round trip. The empty session-level setting survives commit
            # and maps to NULL in mnemosyne_current_tenant().
            cur.execute("RESET ALL; RESET ROLE; SELECT set_config('mnemosyne.tenant_id', '', false)")

    def _reset_for_reuse(self, conn: Any) -> bool:
        try:
            if getattr(conn, "closed", False):
                return False
            conn.rollback()  # drop any aborted-transaction state before reuse
            # RESET ALL cannot reset psycopg's own transaction defaults. Run
            # the reset outside the next caller's transaction and avoid a
            # separate BEGIN and COMMIT on every checkout.
            conn.autocommit = True
            conn.read_only = conn.deferrable = conn.isolation_level = None
            self._clear_tenant(conn)
            if self._require_safe_role:
                assert_postgres_safe_role(conn, surface="PostgresEngine")
            conn.autocommit = False
        except Exception:
            return False
        return True

    def release(self, conn: Any) -> None:
        if getattr(conn, "closed", False):
            return
        with self._lock:
            if len(self._idle) < self._max_idle:
                self._idle.append(conn)
                return
        self.discard(conn)

    def discard(self, conn: Any) -> None:
        try:
            conn.close()
        except Exception:  # pragma: no cover - a failing close is already terminal
            pass

    def close_all(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
        for conn in idle:
            self.discard(conn)


class _PostgresConnections:
    """Share the engine's connection lifecycle without sharing connections between stores."""

    def _init_pool(self, max_idle: int = 1) -> None:
        self._conn_reuse = env_flag("MNEMOSYNE_PG_CONN_REUSE", default=True)
        self._max_idle = max_idle
        self._pool: _PostgresConnectionPool | None = None
        self._pool_lock = threading.Lock()

    def _session(self) -> Any:
        if not self._conn_reuse:
            return self._new_connection()
        with self._pool_lock:
            if self._pool is None:
                # A bound factory would retain the owner and leak idle sockets
                # across short-lived MCP facades until cyclic collection.
                owner = weakref.proxy(self)
                self._pool = _PostgresConnectionPool(
                    lambda: owner._new_connection(), self._max_idle, self.require_safe_role,
                )
                weakref.finalize(self, self._pool.close_all)
        return self._pool.acquire()

    def _new_connection(self) -> Any:
        conn = self._psycopg.connect(self.dsn)
        try:
            if self.require_safe_role:
                assert_postgres_safe_role(conn, surface=type(self).__name__)
            return conn
        except BaseException:
            conn.close()
            raise

    def connect(self) -> Any:
        """Return an independent connection for callers outside the internal pool."""
        return self._new_connection()

    def close_connections(self) -> None:
        if self._pool is not None:
            self._pool.close_all()

    def close(self) -> None:
        """Release idle connections. Future work can reopen them on demand."""
        self.close_connections()
