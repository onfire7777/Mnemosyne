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
