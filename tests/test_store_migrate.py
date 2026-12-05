"""mneme store migrate copies raw rows across backends: times, trust, provenance, audit chain and erasures intact."""

from __future__ import annotations

import copy
import json
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "chaos"))
import _chaos_harness as H  # noqa: E402

from mnemosyne.audit_chain import build_audit_chain, local_hmac_provider, verify_audit_chain  # noqa: E402
from mnemosyne.engine import Intention, LocalMemoryEngine  # noqa: E402
from mnemosyne.knowledge_pages import KnowledgePage  # noqa: E402
from mnemosyne.models import Evidence, Preference  # noqa: E402
from mnemosyne.observations import Observation  # noqa: E402
from mnemosyne.privacy import ErasureMode  # noqa: E402
from mnemosyne._engine_prospective import ProspectiveOperatingPoint, TriggerEvaluationContext  # noqa: E402
from mnemosyne.sqlite_engine import SqliteEngine, WorkingMemoryItem  # noqa: E402
from mnemosyne.store_migrate import migrate_store  # noqa: E402

TENANTS = ("t-alpha", "t-beta")
SECRET = "my locker code is 4417"
_OP = ProspectiveOperatingPoint(operating_point_id="op", threshold=0.8, measured_precision=0.95,
                                measured_recall=0.9, measurement_cid="m")


def _populate(engine: LocalMemoryEngine) -> None:
    for seed, tenant in enumerate(TENANTS):
        H.apply_workload(engine, H.build_workload(seed + 3, tenant=tenant))
        cid = engine.append_evidence(Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat",
                                              content=f"Remind me to file taxes ({tenant}).", trust_tier=2, session_id="s1",
                                              capability_tags=["prospective-memory"],
                                              access_policy={"tenant": tenant}))
        secret = engine.append_evidence(Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat",
                                                 content=f"{SECRET} ({tenant})", access_policy={"tenant": tenant}))
        engine.forget(tenant, secret, erasure_mode=ErasureMode.TOMBSTONE_RECOMPUTE)
        hard = engine.append_evidence(Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat",
                                               content=f"legal hold note ({tenant})", access_policy={"tenant": tenant}))
        engine.forget(tenant, hard, requested_by="legal", erasure_mode=ErasureMode.HARD_DELETE_LEGAL)
        engine.add_preference(Preference(tenant_id=tenant, user_id="u", category="tone", statement="Be brief.",
                                         source_evidence_cids=[cid], access_policy={"tenant": tenant}))
        due = datetime(2026, 1, 2, tzinfo=UTC)
        for name, at in (("fired", due), ("pending", due + timedelta(days=400))):
            engine.schedule_intention(Intention(
                intention_id=f"intention-{name}", tenant_id=tenant, user_id="u", agent_id="agent",
                trigger_type="exact_time", trigger_expression={"at": at.isoformat()},
                action={"type": "remind", "message": "File taxes."}, status="scheduled", priority="normal",
                due_at=at, dependencies=[],
                reschedule_history=[], cancellation_state=None, evidence_ids=[cid]))
        engine.evaluate_due_intentions(tenant, evaluated_at=due + timedelta(minutes=1), operating_point=_OP,
                                       trigger_context=TriggerEvaluationContext(
                                           infrastructure_available=True, tenant_id=tenant, events=[], conditions={}))
        now = datetime.now(UTC)
        engine.put_working(WorkingMemoryItem(item_id="w1", tenant_id=tenant, session_id="s1", user_id="u",
                                             agent_id="agent", kind="conversation_turn", task_id="task",
                                             content="Draft the reply.", created_at=now,
                                             expires_at=now + timedelta(hours=12), evidence_ids=[cid]))
        engine.observation_upsert(Observation(tenant_id=tenant, observation_id="obs-1", user_id="u",
                                              subject="taxes", topic="deadline", content="Taxes are due soon.",
                                              source_evidence_cids=[cid]))
        engine.knowledge_page_create(KnowledgePage(tenant_id=tenant, page_id="kp-1", path="admin/taxes",
                                                   title="Taxes", content_markdown="Taxes are due soon.",
                                                   source_observation_ids=["obs-1"]))
    engine._learning_data = {TENANTS[0]: {"receipts": {"r1": {"ok": True}}, "episodes": {}, "credit": {},
                                          "stats": {"s": {"n": 2}}, "artifacts": {}, "defects": {}, "policy": {}}}
    engine._persist()


@pytest.fixture
def local_store(tmp_path: Path) -> Path:
    store = tmp_path / "src" / "memory.json"
    engine = LocalMemoryEngine(store_path=store)
    _populate(engine)
    engine.close()
    (store.parent / "objects" / "ab").mkdir(parents=True)
    (store.parent / "objects" / "ab" / ("ab" * 32)).write_bytes(b"blob")
    return store


def _strict(export: dict) -> dict:
    """Exports as the engines give them; only the documented branch timestamp format may differ."""
    out = copy.deepcopy(export)
    for row in out["branches"]:
        row.pop("created_at", None)
    out.pop("tenants", None)  # the same rows again, per tenant
    return {key: sorted(value, key=lambda item: json.dumps(item, sort_keys=True)) if isinstance(value, list) else value
            for key, value in out.items() if key != "policy"}


def _assert_same_memory(source, target) -> None:
    src, dst = source.export_all(), target.export_all()
    assert H.normalise_export(dst) == H.normalise_export(src)  # the parity normaliser
    assert _strict(dst) == _strict(src)  # and nothing it scrubs moved: tx/valid times, ids, links
    for tenant in TENANTS:
        provider = local_hmac_provider("test-only")
        chain = build_audit_chain(source.export_tenant(tenant)["audit_log"], tenant_id=tenant,
                                  provider_name="local-hmac", hmac_provider=provider)
        verify_audit_chain(chain, target.export_tenant(tenant)["audit_log"], tenant_id=tenant, hmac_provider=provider)


def _raw(engine) -> dict:
    """Collections exports leave out: tombstones, intentions, calibrators, learning state."""
    from mnemosyne.store_migrate import _read_local, _read_sqlite

    doc = _read_sqlite(engine.root_dir) if isinstance(engine, SqliteEngine) else _read_local(engine.store_path)
    return {"tombstones": sorted((r["tenant_id"], r["cid"], r["content"]) for r in doc["evidence"] if r["erased"]),
            "intentions": sorted(json.dumps(r, sort_keys=True) for r in doc["intentions"]),
            "learning_state": doc["learning_state"]}


def test_local_to_sqlite_and_back_keeps_every_row(local_store: Path, tmp_path: Path) -> None:
    sqlite_dir, back = tmp_path / "dst" / "memory", tmp_path / "back" / "memory.json"

    plan = migrate_store(f"local:{local_store}", f"sqlite:{sqlite_dir}")
    assert plan["applied"] is False and not sqlite_dir.exists()  # dry run by default
    assert plan["tenants"] == list(TENANTS) and plan["rows"]["evidence"] > 0
    assert plan["erased_evidence_skipped"] == 0

    report = migrate_store(f"local:{local_store}", f"sqlite:{sqlite_dir}", apply=True)
    assert report["applied"] and report["rows"] == plan["rows"]
    assert (tmp_path / "dst" / "memory.runtime.json").exists() or "runtime_state" not in report["side_files"]
    assert (tmp_path / "dst" / "objects" / "ab" / ("ab" * 32)).read_bytes() == b"blob"

    source, target = LocalMemoryEngine(store_path=local_store, read_only=True), SqliteEngine(sqlite_dir)
    try:
        _assert_same_memory(source, target)
        assert _raw(target) == _raw(source)
        # A firing receipt still blocks re-scheduling the fired intention on the new backend.
        fired = next(r for r in target.export_all()["audit_log"] if r["op"] == "fire_intention")
        conn = target._connect(fired["tenant_id"])
        assert conn.execute("SELECT count(*) FROM intention_fire_receipts").fetchone()[0] == 1
    finally:
        target.close()

    migrate_store(f"sqlite:{sqlite_dir}", f"local:{back}", apply=True)
    _assert_same_memory(source, LocalMemoryEngine(store_path=back, read_only=True))
    assert _raw(LocalMemoryEngine(store_path=back, read_only=True)) == _raw(source)


def test_erased_content_never_resurrects(local_store: Path, tmp_path: Path) -> None:
    # A store whose tombstone was tampered back to live content: the deletion log still wins.
    data = json.loads(local_store.read_text())
    tomb = next(row for row in data["evidence"] if row["erased"])
    tomb.update(erased=False, content=SECRET)
    local_store.write_text(json.dumps(data))
    target = tmp_path / "dst" / "memory"

    report = migrate_store(str(local_store), f"sqlite:{target}", apply=True)

    assert report["erased_evidence_skipped"] == 1
    for file in target.glob("*.db"):
        conn = sqlite3.connect(file)
        rows = conn.execute("SELECT content FROM evidence").fetchall()
        conn.close()
        assert all(SECRET not in content for (content,) in rows)
    assert all(SECRET.encode() not in file.read_bytes() for file in target.rglob("*") if file.is_file())


def test_refuses_non_empty_targets_unsupported_backends_and_unfinished_jobs(local_store: Path, tmp_path: Path) -> None:
    taken = tmp_path / "taken" / "memory"
    taken.mkdir(parents=True)
    (taken / "x.db").write_bytes(b"")
    with pytest.raises(ValueError, match="not empty"):
        migrate_store(f"local:{local_store}", f"sqlite:{taken}", apply=True)
    with pytest.raises(ValueError, match="not empty"):
        migrate_store(f"local:{taken}/x.db", f"local:{local_store}")
    stale = tmp_path / "stale" / "memory"
    stale.parent.mkdir()
    (stale.parent / "memory.runtime.json").write_text("{}")  # left by an earlier store of that name
    with pytest.raises(ValueError, match="side files already exist"):
        migrate_store(f"sqlite:{taken}", f"sqlite:{stale}")
    with pytest.raises(ValueError, match="Postgres"):
        migrate_store(f"local:{local_store}", "postgresql://user@localhost/db")

    sqlite_dir = tmp_path / "s" / "memory"
    migrate_store(f"local:{local_store}", f"sqlite:{sqlite_dir}", apply=True)
    conn = sqlite3.connect(next(sqlite_dir.glob("*.db")))
    with conn:
        conn.execute("INSERT INTO runtime_jobs(id, tenant_id, kind, created_at, updated_at) "
                     "VALUES ('j', (SELECT tenant_id FROM branches LIMIT 1), 'ingest', 'x', 'x')")
    conn.close()
    with pytest.raises(ValueError, match="unfinished background jobs"):
        migrate_store(f"sqlite:{sqlite_dir}", f"local:{tmp_path / 'b' / 'memory.json'}")


def test_cli_store_migrate_plans_then_applies(local_store: Path, tmp_path: Path, capsys) -> None:
    from mnemosyne.cli import main

    target = tmp_path / "cli" / "memory"
    main(["store", "migrate", "--from", f"local:{local_store}", "--to", f"sqlite:{target}"])
    assert json.loads(capsys.readouterr().out)["applied"] is False and not target.exists()
    main(["store", "migrate", "--from", f"local:{local_store}", "--to", f"sqlite:{target}", "--apply"])
    assert json.loads(capsys.readouterr().out)["applied"] is True
    assert sorted(SqliteEngine(target).export_all()["tenants"][i]["tenant_id"] for i in range(2)) == list(TENANTS)


def test_sqlite_to_sqlite_keeps_the_profile_owner_binding(local_store: Path, tmp_path: Path) -> None:
    from mnemosyne.shared_profile import bind_sqlite_owner

    first, second = tmp_path / "one" / "memory", tmp_path / "two" / "memory"
    migrate_store(f"local:{local_store}", f"sqlite:{first}", apply=True)
    bind_sqlite_owner(first, TENANTS[0], "u")
    assert migrate_store(f"sqlite:{first}", f"local:{tmp_path / 'l.json'}")["not_carried"] == {
        "profile_owner_bindings": 1}

    migrate_store(f"sqlite:{first}", f"sqlite:{second}", apply=True)

    target = SqliteEngine(second)
    try:
        conn = target._connect(TENANTS[0])
        assert conn.execute("SELECT value FROM meta WHERE key = 'shared_profile_owner'").fetchone()[0] == "u"
        # The binding's write guard came too, not just its meta row.
        with pytest.raises(sqlite3.IntegrityError, match="shared profile owner mismatch"):
            conn.execute("UPDATE working_memory SET user_id = 'someone-else'")
    finally:
        target.close()
    with pytest.raises(ValueError, match="another profile owner"):
        bind_sqlite_owner(second, TENANTS[0], "someone-else")
