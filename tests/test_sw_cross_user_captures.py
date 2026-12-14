"""Captures, ingests and observations belong to the person they were written for, whoever the writer was.

The Postgres half runs only when MNEMOSYNE_POSTGRES_DSN is set (and psycopg is installed).
"""

from __future__ import annotations

import os
from functools import wraps
from uuid import uuid4

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.ingestion import IngestionPipeline
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.queue import InProcessQueue
from mnemosyne.storage import LocalObjectStore

ACTORS = ("user", "assistant", "tool", "external")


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


def test_offline_capture_acknowledges_distinct_document_segments(engine, tmp_path) -> None:
    from mnemosyne.models import Evidence

    tenant = f"seg-{uuid4().hex[:10]}"
    tools = _tools(engine, tmp_path)
    cids = set()
    for segment in ("doc:one", "doc:two"):
        def replay():
            row = Evidence(tenant, "alice", "user", "document", "I prefer green tea.",
                           document_segment_id=segment)
            return tools._capture_evidence(row, "main", None, None)

        cid, created, repeated, _ = replay()
        assert created and not repeated
        assert engine.get_evidence(tenant, cid).document_segment_id == segment
        assert replay()[:3] == (cid, False, True)
        cids.add(cid)
    assert len(cids) == 2


def test_capture_hashes_large_text_once_for_all_identity_probes(monkeypatch):
    import hashlib
    import json
    from types import SimpleNamespace

    from mnemosyne import ids

    marker = "🧭Zürich" * 4096
    text = f'Header\n"{marker}"\\\tend'
    data = {"tenant_id": "t", "source_type": "chat", "content_pointer": None, "modality": "text"}
    encoded = json.dumps({"content": text, "metadata": data}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    processed = []

    class CountingHash:
        def __init__(self, initial=b""):
            self.hash = hashlib.sha256()
            self.update(initial)

        def update(self, chunk):
            processed.append(len(chunk))
            self.hash.update(chunk)

        def __getattr__(self, key):
            return getattr(self.hash, key)

    monkeypatch.setattr(ids, "hashlib", SimpleNamespace(sha256=CountingHash))
    with LocalMemoryEngine() as engine:
        receipt = MemoryTools(engine).capture("t", "alice", "assistant", "chat", text, session_id="one")
        assert receipt["created"] and receipt["cid"] == hashlib.sha256(encoded.encode()).hexdigest()
    # One pass for all candidate keys and one independent pass by the store.
    assert sum(processed) < 2 * len(encoded.encode()) + 4096


@pytest.mark.parametrize("collision", ["retry", "owner", "session"])
def test_racing_capture_reports_the_row_it_actually_admitted(engine, monkeypatch, collision):
    """Let a second real capture commit after the first caller's empty legacy lookup."""
    tenant = "race-" + uuid4().hex
    tools, append = MemoryTools(engine), engine.append_evidence
    winner = {}

    def capture(owner="alice", session="s1"):
        return tools.capture(tenant, owner, "assistant", "conversation", "The launch is green.", session_id=session)

    @wraps(append)
    def interleave(*args, **kwargs):
        if not winner:
            winner["receipt"] = None
            winner["receipt"] = capture()
        return append(*args, **kwargs)

    owner = "bob" if collision == "owner" else "alice"
    session = "s2" if collision == "session" else "s1"
    monkeypatch.setattr(engine, "append_evidence", interleave)
    result = capture(owner, session)
    first = winner["receipt"]
    assert first["created"] and not first["idempotent"]
    assert result["created"] == (collision != "retry")
    assert result["idempotent"] == (collision == "retry")
    assert (result["cid"] == first["cid"]) == (collision == "retry")
    row = engine.get_evidence(tenant, result["cid"])
    assert (row.user_id, row.session_id) == (owner, session)
    assert capture(owner, session)["idempotent"]
    assert capture()["cid"] == first["cid"]


@pytest.mark.parametrize("erased", [False, True])
def test_removing_another_writers_copy_cannot_rename_or_revive_a_capture(engine, erased):
    tenant, tools = "stable-" + uuid4().hex, MemoryTools(engine)

    def write(owner):
        return tools.capture(tenant, owner, "assistant", "chat", "The bakery opens at seven.",
                             session_id="today", trust_tier=2)

    alice, bob = write("alice")["cid"], write("bob")["cid"]
    if erased:
        assert engine.forget(tenant, bob)["erased"]
    assert engine.forget(tenant, alice, requested_by="legal", erasure_mode="hard_delete_legal")["erased"]
    again = write("bob")
    assert (again["cid"], again["created"], again["idempotent"]) == (bob, False, not erased)
    live = [row["cid"] for row in engine.export_tenant(tenant)["evidence"] if not row["erased"]]
    assert live == ([] if erased else [bob])


def test_identical_text_keeps_each_writers_provenance_after_owner_collision(engine):
    tenant, tools = "actors-" + uuid4().hex, MemoryTools(engine)

    def write(owner, actor, tier):
        return tools.capture(tenant, owner, actor, "chat", "The bakery opens at seven.",
                             session_id="today", trust_tier=tier)

    # The legacy CID, then the owner/session CID, are already occupied.
    writers = [("alice", "assistant", 2), ("bob", "assistant", 2), ("bob", "user", 1), ("bob", "tool", 3)]
    first = [write(*args) for args in writers]
    assert len({r["cid"] for r in first if r["created"]}) == len(writers)
    for args, receipt in zip(writers, first, strict=True):
        row = engine.get_evidence(tenant, receipt["cid"])
        assert (row.user_id, row.actor, row.trust_tier) == args
        again = write(*args)
        assert again["idempotent"] and again["cid"] == receipt["cid"]


def test_fresh_statements_keep_their_session_after_an_unscoped_erasure(engine):
    tenant, tools = "fresh-" + uuid4().hex, MemoryTools(engine)

    def write(session, fresh=True):
        return tools.capture(tenant, "alice", "user", "chat", "The bakery opens at seven.",
                             session_id=session, fresh_user_statement=fresh)

    original = write("old", False)["cid"]
    assert engine.forget(tenant, original)["erased"]
    first, second = write("today"), write("tomorrow")
    assert first["created"] and second["created"] and first["cid"] != second["cid"]
    for session, receipt in [("today", first), ("tomorrow", second)]:
        assert engine.get_evidence(tenant, receipt["cid"]).session_id == session
        assert write(session)["cid"] == receipt["cid"]
    assert engine.forget(tenant, first["cid"])["erased"]
    assert write("tomorrow")["cid"] == second["cid"]
    replay = write("old", False)
    assert not replay["created"] and not replay["idempotent"] and engine.evidence_is_erased(tenant, original)


@pytest.mark.parametrize("erase", [False, True])
def test_duplicate_and_blocked_replay_do_not_reembed(engine, monkeypatch, erase):
    from tests.records import seed_evidence

    tenant = "repeat-" + uuid4().hex
    text = "The amber mountain is visible."

    def write():
        return seed_evidence(engine, tenant, "alice", text)

    cid = write()
    if erase:
        assert engine.forget(tenant, cid)["erased"]

    def offline(self, incoming):
        pytest.fail("a duplicate or erased body was sent to the embedding provider")

    monkeypatch.setattr(type(engine.adapters.embedding), "embed", offline)
    assert write() == cid
    assert (engine.get_evidence(tenant, cid) is None) == erase
    ops = [e["op"] for e in engine.export_tenant(tenant)["audit_log"]]
    assert ("append_evidence.blocked_erased_replay" if erase else "append_evidence.noop_dedup") in ops
