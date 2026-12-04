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


def test_postgres_refuses_a_store_stamped_by_a_newer_release() -> None:
    import psycopg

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
