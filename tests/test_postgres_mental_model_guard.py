"""Offline failure injection. Transaction visibility and blocking run on real PostgreSQL in refresh_live."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from mnemosyne.postgres_engine import PostgresEngine, _stable_uuid
from tests.records import registered_owner


@pytest.fixture
def guard():
    engine = PostgresEngine("postgresql://unit-test-fake", require_safe_role=False)
    engine._psycopg = SimpleNamespace(rows=SimpleNamespace(dict_row=None))
    engine._jsonb = lambda value: value
    conn = MagicMock(closed=False)
    conn.__enter__.return_value = conn
    engine._new_connection = MagicMock(return_value=conn)
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = []
    statements = []

    def execute(sql, params=None):
        sql = " ".join(sql.split())
        statements.append((sql, params))
        cursor.fetchone.return_value = registered_owner(sql, params)

    cursor.execute.side_effect = execute
    yield engine, cursor, statements
    engine.close_connections()


def test_invalid_external_evidence_id_is_missing_without_database_access(guard):
    engine, _, _ = guard
    assert engine.get_evidence("t", "external-adapter-hit") is None
    engine._new_connection.assert_not_called()


def test_cross_tenant_calls_rejected_before_query(guard):
    engine, _, statements = guard
    with engine.mental_model_guard("t"):
        count = len(statements)
        for call in (lambda: engine.get_mental_model_record("other", "m"),
                     lambda: engine.get_evidence("other", "ab" * 32),
                     lambda: engine.export_tenant("other")):
            with pytest.raises(ValueError, match="tenant scope"):
                call()
        with pytest.raises(ValueError, match="tenant scope"), engine.mental_model_guard("other"):
            pytest.fail("cross-tenant guard entered")
        assert len(statements) == count


@pytest.mark.parametrize("failure", ["pg_advisory_xact_lock_shared", "FROM observations o"])
def test_publication_aborts_before_writing_or_creating_missing_schema(guard, failure):
    engine, cursor, statements = guard
    original = cursor.execute.side_effect

    def fail(sql, params=None):
        original(sql, params)
        if failure in statements[-1][0]:
            raise RuntimeError("unavailable")

    cursor.execute.side_effect = fail
    with pytest.raises(RuntimeError, match="unavailable"), engine.mental_model_guard("t"):
        assert failure == "FROM observations o", "entered guard after lock failure"
        engine.export_tenant("t")
    assert engine._active_mental_model_connection("t") is None
    assert not any(sql.startswith(("CREATE", "ALTER TABLE", "UPDATE mental_models")) for sql, _ in statements)


@pytest.mark.parametrize("operation", ["merge", "discard", "forget"])
def test_writers_lock_external_name_then_storage_key(guard, operation):
    engine, cursor, statements = guard
    tenant = "alpha"
    original = cursor.execute.side_effect

    def deny_write_lock(sql, params=None):
        original(sql, params)
        if "mnemosyne.source_guard:" in sql:
            raise TimeoutError("source guard")

    cursor.execute.side_effect = deny_write_lock
    with pytest.raises(TimeoutError, match="source guard"):
        if operation == "forget":
            engine.forget(tenant, "aa" * 32)
        else:
            getattr(engine, operation)("feat", tenant_id=tenant)
    assert not any(sql.startswith(("LOCK TABLE", "INSERT", "UPDATE", "DELETE")) for sql, _ in statements)
    assert [(sql, params) for sql, params in statements if "pg_advisory_xact_lock(" in sql] == [
        ("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (tenant,)),
        ("SELECT pg_advisory_xact_lock(hashtextextended('mnemosyne.source_guard:' || %s::text, 0))",
         (_stable_uuid("tenant", tenant),)),
    ]
