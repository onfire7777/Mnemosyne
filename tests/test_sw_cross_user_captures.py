"""Captures, ingests and observations belong to the person they were written for, whoever the writer was.

The Postgres half runs only when MNEMOSYNE_POSTGRES_DSN is set (and psycopg is installed).
"""

from __future__ import annotations

import os
from uuid import uuid4

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.ingestion import IngestionPipeline
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.queue import InProcessQueue
from mnemosyne.sqlite_engine import SqliteEngine
from mnemosyne.storage import LocalObjectStore

ACTORS = ("user", "assistant", "tool", "external")


@pytest.fixture(params=["local", "sqlite", "postgres"])
def engine(request, tmp_path):
    if request.param == "local":
        value = LocalMemoryEngine()
    elif request.param == "sqlite":
        value = SqliteEngine(tmp_path / "db")
    else:
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("live PostgreSQL DSN not configured")
        pytest.importorskip("psycopg")
        from mnemosyne.postgres_engine import PostgresEngine

        value = PostgresEngine(dsn)
    yield value
    if hasattr(value, "close_connections"):
        value.close_connections()
    else:
        value.close()


def _tools(engine, tmp_path) -> MemoryTools:
    pipeline = IngestionPipeline(engine, LocalObjectStore(tmp_path / "objects"), queue=InProcessQueue())
    return MemoryTools(engine=engine, ingestion=pipeline)


def test_every_writer_kind_is_readable_by_its_owner_only(engine, tmp_path) -> None:
    tenant = f"cuc-{uuid4().hex[:10]}"
    tools = _tools(engine, tmp_path)
    cids = {
        actor: tools.capture(tenant, "alice", actor, "chat", f"{actor} note: Alice's salary is 140k at Globex.")["cid"]
        for actor in ACTORS
    }
    cids["ingest"] = tools.ingest(
        tenant, "alice", "tool", "document", "Imported: Alice salary at Globex is 140k.", trust_tier=2
    )["cid"]
    obs = tools.observation_upsert(tenant, "alice", "alice", "compensation", "Alice earns 140k at Globex.")
    obs_id = obs["observation_id"]

    def seen(user: str | None) -> set[str]:
        found = {hit["id"] for hit in tools.search(tenant, "Alice salary 140k Globex", user_id=user)["hits"]}
        for hit in tools.deep_search(tenant, "Alice salary 140k Globex", user_id=user)["hits"]:
            found.add(hit["id"])
        for cid in cids.values():
            try:
                tools.get(tenant, cid, user_id=user)
                found.add("get:" + cid)
            except KeyError:
                pass
        return found

    alice = seen("alice")
    assert all(cid in alice and "get:" + cid in alice for cid in cids.values())
    assert obs_id in alice
    for other in ("bob", None):
        leaked = seen(other) & ({*cids.values(), obs_id} | {"get:" + cid for cid in cids.values()})
        assert not leaked, (other, leaked)
    bob_context = tools.prepare_context(tenant, "bob", "s-bob", "What is Alice's salary at Globex?")
    assert "140k" not in str(bob_context)
    alice_context = tools.prepare_context(tenant, "alice", "s-alice", "What is my salary at Globex?")
    assert "140k" in str(alice_context)


def test_working_promote_replays_cases_as_the_owner_of_captured_sources() -> None:
    from datetime import UTC, datetime

    from mnemosyne.security import SessionIdentity

    now = datetime(2026, 7, 18, 12, 0, tzinfo=UTC)
    scope = {"tenant_id": "t", "session_id": "s", "user_id": "alice", "agent_id": "a", "task_id": "task",
             "branch": "main"}
    tools = MemoryTools(LocalMemoryEngine())
    cid = tools.capture("t", "alice", "user", "episode", "Finish the scoped task", session_id="s")["cid"]
    item_id = tools.working_seed(
        **scope, kind="active_goal", content="Finish the scoped task", evidence_ids=[cid], ttl_seconds=30,
        created_at=now, role="agent", source_trust_tier=1,
        session_identity=SessionIdentity("t", "alice", "agent", 1, agent_id="a", session_id="s"),
    )["item"]["item_id"]
    promoted = tools.working_promote(
        **scope, item_id=item_id, as_of=now,
        cases=[{"id": "pass", "signature": "task", "query": "Finish", "expected_substring": "Finish"}],
        role="operator", source_trust_tier=0,
        session_identity=SessionIdentity("t", "alice", "operator", 0, agent_id="a", session_id="s"),
    )
    assert promoted["gate"]["promoted"] is True


def test_postgres_schema_repair_keeps_owner_scoped_embeddings(tmp_path) -> None:
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("live PostgreSQL DSN not configured")
    pytest.importorskip("psycopg")
    from mnemosyne.postgres_engine import PostgresEngine, _cid_to_bytes, _stable_uuid

    tenant = f"cuc-pg-{uuid4().hex[:10]}"
    engine = PostgresEngine(dsn)
    try:
        cid = MemoryTools(engine).capture(tenant, "alice", "assistant", "chat", "Alice prefers green tea.")["cid"]
        db_tenant_id = _stable_uuid("tenant", tenant)
        with engine.connect() as conn, conn.cursor() as cur:
            engine._set_tenant(cur, db_tenant_id)  # noqa: SLF001 - run the repair every write path runs
            engine._ensure_evidence_vector_schema(cur)  # noqa: SLF001
            cur.execute(
                "SELECT embedding_partition, embedding IS NOT NULL FROM evidence"
                " WHERE tenant_id = %s AND branch = 'main' AND cid = %s",
                (db_tenant_id, _cid_to_bytes(cid)),
            )
            assert cur.fetchone() == ("public", True)
    finally:
        engine.close_connections()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_owner_scope_captures_limits_legacy_tenant_wide_captures_to_their_owner(backend, tmp_path, capsys) -> None:
    import json

    from mnemosyne import cli
    from mnemosyne.models import Evidence

    flags = ["--backend", backend]
    if backend == "postgres":
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("live PostgreSQL DSN not configured")
        pytest.importorskip("psycopg")
        flags += ["--postgres-dsn", dsn]
    else:
        flags += ["--store", str(tmp_path / ("store.json" if backend == "local" else "db"))]
    tenant = f"cuc-legacy-{uuid4().hex[:10]}"
    engine = cli.load_engine(cli.build_parser().parse_args([*flags, "search", "--tenant", tenant, "--query", "x"]))
    legacy = engine.append_evidence(Evidence(  # what capture wrote before captures were owner-scoped
        tenant_id=tenant, user_id="alice", actor="assistant", source_type="chat",
        content="Alice's salary is 140k.", access_policy={"tenant": tenant}))
    shared = engine.append_evidence(Evidence(
        tenant_id=tenant, user_id="", actor="system", source_type="relation_self_attested",
        content="Acme uses Postgres.", access_policy={"tenant": tenant}))
    engine.append_evidence(Evidence(  # source-sync truth is the tenant's, never one syncer's
        tenant_id=tenant, user_id="alice", actor="user", source_type="markdown_git",
        content="Acme deploys on Fridays.", capability_tags=["human-source-truth"], access_policy={"tenant": tenant}))
    engine.close_connections() if hasattr(engine, "close_connections") else engine.close()

    def run(*argv: str) -> dict:
        cli.main([*flags, *argv])
        return json.loads(capsys.readouterr().out)

    def bob_sees_salary() -> bool:
        hits = run("search", "--tenant", tenant, "--user", "bob", "--query", "Alice salary 140k")["hits"]
        return any(hit["id"] == legacy for hit in hits)

    report = run("owner-scope-captures", "--tenant", tenant)
    assert report["candidates"] == [legacy] and report["applied"] is False and report["applied_count"] == 0
    assert bob_sees_salary()  # a report changes nothing
    applied = run("owner-scope-captures", "--tenant", tenant, "--apply")
    assert applied["applied_count"] == 1 and applied["owners"] == ["alice"]
    assert not bob_sees_salary()
    alice = run("search", "--tenant", tenant, "--user", "alice", "--query", "Alice salary 140k")["hits"]
    assert any(hit["id"] == legacy for hit in alice)
    assert run("get", "--tenant", tenant, "--user", "bob", "--id", shared)["record"]  # unowned rows stay shared
    assert run("owner-scope-captures", "--tenant", tenant)["candidate_count"] == 0
