"""Publication transaction/SQL contracts against fakes; no live PostgreSQL."""

from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import pytest

from mnemosyne.mental_model_storage import MentalModelConflict
from mnemosyne.postgres_engine import PostgresEngine, _stable_uuid


def _record() -> dict[str, Any]:
    return {"tenant_id": "t", "branch": "main", "model_id": "m", "owner_id": "u",
            "name": "Launch", "question": "When is launch?", "scope": {},
            "created_at": "2026-10-22T00:00:00+00:00", "updated_at": "2026-10-22T00:00:00+00:00",
            "status": "pending", "answer": None, "corpus_fingerprint": None,
            "source_evidence_cids": [], "revisions": [], "version": 1}


class Cursor:
    def __init__(self, conn):
        self.conn = conn
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        sql = " ".join(sql.split())
        if sql.startswith("SET TRANSACTION") and self.conn.transaction_started:
            raise RuntimeError("isolation change after first query")
        self.conn.statements.append((sql, params))
        if sql.startswith("SELECT"):
            self.conn.transaction_started = True
        self.rows = []
        if (
            sql.startswith("LOCK TABLE")
            or "pg_advisory_xact_lock_shared" in sql
        ) and self.conn.lock_error:
            raise RuntimeError("lock timeout")
        if sql.startswith("SELECT record FROM mental_models"):
            self.rows = [{"record": copy.deepcopy(self.conn.model)}] if self.conn.model else []
        elif sql.startswith("SELECT version FROM mental_models"):
            self.rows = [{"version": self.conn.model["version"]}] if self.conn.model else []
        elif sql.startswith("UPDATE mental_models"):
            self.conn.model = copy.deepcopy(params[1])
            self.rows = [{"version": self.conn.model["version"]}]
        elif sql.startswith("DELETE FROM mental_models"):
            self.conn.model = None

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class Connection:
    def __init__(self):
        self.statements = []
        self.commits = self.rollbacks = 0
        self.closed = self.lock_error = False
        self.transaction_started = False
        self.model = _record()
        self.committed = copy.deepcopy(self.model)

    def cursor(self, **kwargs):
        return Cursor(self)

    def commit(self):
        self.commits += 1
        self.transaction_started = False
        self.committed = copy.deepcopy(self.model)

    def rollback(self):
        self.rollbacks += 1
        self.transaction_started = False
        self.model = copy.deepcopy(self.committed)

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *args):
        self.commit() if exc_type is None else self.rollback()
        self.close()
        return False


@pytest.fixture(params=[True, False], ids=["pooled", "fresh"])
def backend(request):
    engine = PostgresEngine("postgresql://unit-test-fake", require_safe_role=False)
    engine._conn_reuse = request.param
    engine._psycopg = SimpleNamespace(rows=SimpleNamespace(dict_row=None))
    engine._jsonb = lambda value: value
    connections = []

    def connect():
        connection = Connection()
        connections.append(connection)
        return connection

    engine._new_connection = connect
    yield engine, connections
    engine.close_connections()


def test_final_reads_and_model_cas_use_one_source_locked_transaction(backend):
    engine, connections = backend
    with engine.mental_model_guard("t"):
        conn = connections[0]
        commits = conn.commits
        model = engine.get_mental_model_record("t", "m")
        assert engine.get_evidence("t", "ab" * 32) is None
        assert engine.export_tenant_filtered("t", {"tenant_id": "t", "user_id": "u"})["evidence"] == []
        updated = engine.save_mental_model_record("t", "m", model, expected_version=1)
        assert updated["version"] == 2
        assert engine.get_mental_model_record("t", "m") == updated
        assert engine.list_mental_model_records("t") == [updated]
        engine.export_tenant("t")
        assert len(connections) == 1 and conn.commits == commits
        statements = [sql for sql, _ in conn.statements]
        lock = "SELECT pg_advisory_xact_lock_shared(hashtextextended('mnemosyne.source_guard:' || %s::text, 0))"
        tenant_row_lock = "SELECT id FROM tenants WHERE id = %s FOR SHARE"
        assert statements.count(lock) == 1
        assert statements.count(tenant_row_lock) == 1
        assert not any(sql.startswith("LOCK TABLE") for sql in statements)
        first_select = next(i for i, sql in enumerate(statements) if sql.startswith("SELECT record"))
        assert statements.index("SET TRANSACTION ISOLATION LEVEL READ COMMITTED") < statements.index(lock) < first_select
        assert "SET LOCAL lock_timeout = '5s'" in statements
        assert not any(sql.startswith(("ALTER TABLE", "CREATE", "INSERT INTO tenants", "INSERT INTO branches")) for sql in statements)
        bindings = [params for sql, params in conn.statements if "set_config('mnemosyne.tenant_id', %s, true)" in sql]
        assert bindings and all(params == (str(_stable_uuid("tenant", "t")),) for params in bindings)
    assert conn.commits == commits + 1
    assert conn.committed["version"] == 2
    assert engine._active_mental_model_connection("t") is None


def test_invalid_external_evidence_id_is_missing_without_database_access(backend):
    engine, connections = backend
    assert engine.get_evidence("t", "external-adapter-hit") is None
    assert connections == []


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_final_validation_error_rolls_back_write_and_clears_pin(backend, operation):
    engine, connections = backend
    with pytest.raises(RuntimeError, match="source invalid"):
        with engine.mental_model_guard("t"):
            if operation == "update":
                engine.save_mental_model_record("t", "m", _record(), expected_version=1)
            else:
                assert engine.delete_mental_model_record("t", "m", expected_version=1)
            raise RuntimeError("source invalid")
    assert connections[0].committed == _record()
    assert connections[0].model == _record()
    assert connections[0].rollbacks == 2  # clean leased transaction, then failed publication
    assert engine._active_mental_model_connection("t") is None


def test_conflict_rolls_back_outer_transaction(backend):
    engine, connections = backend
    with pytest.raises(MentalModelConflict):
        with engine.mental_model_guard("t"):
            engine.save_mental_model_record("t", "m", _record(), expected_version=2)
    assert connections[0].rollbacks == 2
    assert not any(sql.startswith("UPDATE mental_models") for sql, _ in connections[0].statements)


def test_nested_same_tenant_guard_never_commits_inner_scope(backend):
    engine, connections = backend
    with engine.mental_model_guard("t"):
        commits = connections[0].commits
        with engine.mental_model_guard("t"):
            assert engine.get_mental_model_record("t", "m")["version"] == 1
        assert connections[0].commits == commits
        assert len(connections) == 1


def test_cross_tenant_calls_rejected_before_query(backend):
    engine, connections = backend
    with engine.mental_model_guard("t"):
        count = len(connections[0].statements)
        for call in (lambda: engine.get_mental_model_record("other", "m"),
                     lambda: engine.get_evidence("other", "ab" * 32),
                     lambda: engine.export_tenant("other")):
            with pytest.raises(ValueError, match="tenant scope"):
                call()
        with pytest.raises(ValueError, match="tenant scope"):
            with engine.mental_model_guard("other"):
                pytest.fail("cross-tenant guard entered")
        assert len(connections[0].statements) == count


def test_connection_pin_is_not_shared_with_another_thread(backend):
    engine, connections = backend
    with engine.mental_model_guard("t"):
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(engine._active_mental_model_connection, "other").result() is None
            assert pool.submit(engine.get_mental_model_record, "other", "m").result()["version"] == 1
        assert len(connections) == 2


def test_lock_failure_does_not_enter_body_or_leave_pinned_connection(backend):
    engine, connections = backend
    original = engine._new_connection

    def locked():
        conn = original()
        conn.lock_error = True
        return conn

    engine._new_connection = locked
    with pytest.raises(RuntimeError, match="lock timeout"):
        with engine.mental_model_guard("t"):
            pytest.fail("body entered without source locks")
    assert connections[0].rollbacks == 2
    assert engine._active_mental_model_connection("t") is None


def test_startup_safe_role_probe_does_not_pin_old_snapshot(backend):
    engine, connections = backend
    original = engine._new_connection

    def checked():
        conn = original()
        conn.transaction_started = True  # The fresh-connection role probe queried pg_roles.
        return conn

    engine._new_connection = checked
    with engine.mental_model_guard("t"):
        assert engine.get_mental_model_record("t", "m")["version"] == 1
    assert connections[0].rollbacks >= 1


def test_missing_projection_schema_during_publication_fails_closed(backend, monkeypatch):
    engine, connections = backend
    original = Cursor.execute

    def missing_observations(cursor, sql, params=None):
        if "FROM observations o" in " ".join(sql.split()):
            raise RuntimeError("relation observations does not exist")
        return original(cursor, sql, params)

    monkeypatch.setattr(Cursor, "execute", missing_observations)
    with pytest.raises(RuntimeError, match="relation observations"):
        with engine.mental_model_guard("t"):
            engine.export_tenant("t")
    assert engine._active_mental_model_connection("t") is None
    assert connections[0].rollbacks == 2
    assert not any(sql.startswith(("CREATE", "ALTER TABLE", "UPDATE mental_models"))
                   for sql, _ in connections[0].statements)


def test_source_write_lock_uses_tenant_scoped_advisory_key_not_table_lock(backend):
    engine, connections = backend
    conn_a = Connection()
    conn_b = Connection()
    with conn_a.cursor() as cur_a:
        engine._acquire_tenant_source_write_lock(cur_a, _stable_uuid("tenant", "alpha"))
    with conn_b.cursor() as cur_b:
        engine._acquire_tenant_source_write_lock(cur_b, _stable_uuid("tenant", "beta"))

    sql_a, params_a = conn_a.statements[0]
    sql_b, params_b = conn_b.statements[0]
    expected_sql = "SELECT pg_advisory_xact_lock(hashtextextended('mnemosyne.source_guard:' || %s::text, 0))"
    assert sql_a == expected_sql
    assert sql_b == expected_sql
    assert params_a == (str(_stable_uuid("tenant", "alpha")),)
    assert params_b == (str(_stable_uuid("tenant", "beta")),)
    assert params_a != params_b
    assert not any(s.startswith("LOCK TABLE") for s, _ in conn_a.statements + conn_b.statements)


def test_knowledge_page_create_and_update_inside_mental_model_guard_avoid_exclusive_lock_and_ddl(
    backend, monkeypatch
):
    from mnemosyne.knowledge_pages import KnowledgePage
    from mnemosyne.models import utc_now

    engine, connections = backend
    pages: dict[str, dict[str, Any]] = {}
    original = Cursor.execute

    def kp_execute(cursor, sql, params=None):
        norm = " ".join(sql.split())
        if "FROM knowledge_pages" in norm and "path =" in norm and "page_id !=" not in norm:
            cursor.conn.statements.append((norm, params))
            path = params[2]
            cursor.rows = [
                row for row in pages.values()
                if row["path"] == path and row["status"] not in {"retired", "archived"}
            ]
            return
        if "FROM knowledge_pages" in norm and "page_id !=" in norm:
            cursor.conn.statements.append((norm, params))
            path, page_id = params[2], params[3]
            cursor.rows = [
                row for row in pages.values()
                if row["path"] == path and row["page_id"] != page_id
                and row["status"] not in {"retired", "archived"}
            ]
            return
        if "FROM knowledge_pages" in norm and "page_id = %s" in norm:
            cursor.conn.statements.append((norm, params))
            page_id = params[2]
            cursor.rows = [copy.deepcopy(pages[page_id])] if page_id in pages else []
            return
        if norm.startswith("INSERT INTO knowledge_pages"):
            cursor.conn.statements.append((norm, params))
            now = utc_now()
            pages[params[2]] = {
                "page_id": params[2],
                "tenant_id": params[0],
                "branch": params[1],
                "user_id": params[3],
                "path": params[4],
                "title": params[5],
                "content_markdown": params[6],
                "source_observation_ids": list(params[7]),
                "source_assertion_ids": list(params[8]),
                "source_evidence_cids": list(params[9]),
                "tags": [],
                "version": int(params[11]),
                "status": params[12],
                "trust_tier": int(params[13]),
                "sensitivity": int(params[14]),
                "access_policy": {"tenant": "t"},
                "maintenance": {},
                "created_at": now,
                "updated_at": now,
            }
            cursor.rows = []
            return
        if norm.startswith("UPDATE knowledge_pages SET"):
            cursor.conn.statements.append((norm, params))
            page_id = params[-1]
            row = copy.deepcopy(pages[page_id])
            row.update({
                "user_id": params[0],
                "path": params[1],
                "title": params[2],
                "content_markdown": params[3],
                "version": int(params[8]),
                "status": params[9],
                "updated_at": utc_now(),
            })
            pages[page_id] = row
            cursor.rows = [copy.deepcopy(row)]
            return
        return original(cursor, sql, params)

    class OpCursor(Cursor):
        rowcount = 1

        def execute(self, sql, params=None):
            norm = " ".join(sql.split())
            self.conn.statements.append((norm, params))
            self.rows = []
            if "FROM information_schema.columns" in norm or "FROM pg_indexes" in norm:
                self.rows = [{"1": 1}]

    monkeypatch.setattr(Cursor, "rowcount", 1, raising=False)
    monkeypatch.setattr(Cursor, "execute", kp_execute)
    with engine.mental_model_guard("t"):
        page = KnowledgePage(
            page_id="kp-guard-1",
            tenant_id="t",
            user_id="u",
            path="docs/launch",
            title="Launch",
            content_markdown="# Launch",
            access_policy={"tenant": "t"},
        )
        assert engine.knowledge_page_create(page) == "kp-guard-1"
        updated = KnowledgePage(
            page_id="kp-guard-1",
            tenant_id="t",
            user_id="u",
            path="docs/launch",
            title="Launch v2",
            content_markdown="# Launch v2",
            access_policy={"tenant": "t"},
        )
        saved = engine.knowledge_page_update(updated, expected_version=1)
        assert saved.version == 2

    all_sql = [sql for conn in connections for sql, _ in conn.statements]
    assert not any(
        "pg_advisory_xact_lock(" in sql and "pg_advisory_xact_lock_shared(" not in sql
        for sql in all_sql
    )
    assert not any(sql.startswith(("INSERT INTO tenants", "INSERT INTO branches")) for sql in all_sql)
    assert not any(sql.startswith(("CREATE ", "ALTER TABLE")) for sql in all_sql)


def test_merge_and_discard_acquire_source_write_lock_after_working_lock(backend, monkeypatch):
    engine, _ = backend
    recorded: list[Connection] = []
    original_new = engine._new_connection

    class OpCursor(Cursor):
        rowcount = 0

        def execute(self, sql, params=None):
            norm = " ".join(sql.split())
            self.conn.statements.append((norm, params))
            self.rows = []
            if "FROM information_schema.columns" in norm or "FROM pg_indexes" in norm:
                self.rows = [{"1": 1}]

    class OpConn(Connection):
        def cursor(self, **kwargs):
            return OpCursor(self)

    def make_conn():
        conn = OpConn()
        recorded.append(conn)
        return conn

    monkeypatch.setattr(engine, "_new_connection", make_conn)
    monkeypatch.setattr(engine, "ensure_tenant_and_branch", lambda *args, **kwargs: None)
    del original_new

    report = engine.merge("feat", "main", tenant_id="t")
    assert report.assertions_added == 0
    merge_locks = [
        sql for sql, _ in recorded[-1].statements if "pg_advisory_xact_lock(" in sql
    ]
    assert merge_locks == [
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        "SELECT pg_advisory_xact_lock(hashtextextended('mnemosyne.source_guard:' || %s::text, 0))",
    ]

    for conn in recorded:
        conn.statements.clear()
    engine.discard("feat", tenant_id="t")
    discard_locks = [
        sql for sql, _ in recorded[-1].statements if "pg_advisory_xact_lock(" in sql
    ]
    assert discard_locks == [
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        "SELECT pg_advisory_xact_lock(hashtextextended('mnemosyne.source_guard:' || %s::text, 0))",
    ]


def test_forget_outside_source_transaction_acquires_working_lock_before_source_guard(
    backend, monkeypatch
):
    engine, _ = backend
    recorded: list[Connection] = []

    class ForgetCursor(Cursor):
        def execute(self, sql, params=None):
            norm = " ".join(sql.split())
            self.conn.statements.append((norm, params))
            self.rows = []

    class ForgetConn(Connection):
        def cursor(self, **kwargs):
            return ForgetCursor(self)

    def make_conn():
        conn = ForgetConn()
        recorded.append(conn)
        return conn

    monkeypatch.setattr(engine, "_new_connection", make_conn)
    result = engine._forget("t", "cidv1:deadbeef", "main", "user", "tombstone_recompute")
    assert result["reason"] == "evidence_not_found"
    forget_locks = [
        sql for sql, _ in recorded[-1].statements if "pg_advisory_xact_lock(" in sql
    ]
    assert forget_locks == [
        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
        "SELECT pg_advisory_xact_lock(hashtextextended('mnemosyne.source_guard:' || %s::text, 0))",
    ]

