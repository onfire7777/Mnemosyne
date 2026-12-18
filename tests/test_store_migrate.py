"""mneme store migrate copies raw rows across backends: times, trust, provenance, audit chain and erasures intact."""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import sys
from functools import partial
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "chaos"))
import _chaos_harness as H  # noqa: E402

from mnemosyne.audit_chain import build_audit_chain, local_hmac_provider, verify_audit_chain  # noqa: E402
from mnemosyne.engine import Intention, LocalMemoryEngine  # noqa: E402
from mnemosyne.knowledge_pages import KnowledgePage  # noqa: E402
from mnemosyne.models import Evidence, Preference, Relation, dt_to_json, parse_dt  # noqa: E402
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


@pytest.mark.parametrize("legacy", [False, True], ids=["scoped", "shared-registry"])
def test_same_named_forks_keep_separate_parents_and_merge_receipts_after_migration(tmp_path, legacy):
    from mnemosyne.models import Assertion

    path, sqlite, back = tmp_path / "memory.json", tmp_path / "sql", tmp_path / "back.json"
    reports = {}

    def check(engine):
        branches = {(row["tenant_id"], row["name"]): row for row in engine.export_all()["branches"]}
        for tenant in reports:
            parent = f"{tenant}-private"
            assert set(engine.list_branches(tenant)) == {"main", parent, "draft"}
            branch = branches[tenant, "draft"]
            assert (branch["from_branch"], branch["kind"]) == (parent, tenant + "-kind")
            assert engine.export_tenant(tenant)["merge_log"] == [reports[tenant]]

    with LocalMemoryEngine(path) as engine:
        for tenant in ("blue", "green"):
            parent = f"{tenant}-private"
            engine.branch(parent, tenant_id=tenant)
            engine.branch("draft", frm=parent, kind=tenant + "-kind", tenant_id=tenant)
            engine.upsert_assertion(Assertion(tenant, "studio", "location", tenant), "draft")
            reports[tenant] = engine.merge("draft", tenant_id=tenant).to_dict()
        check(engine)
        if legacy:
            # Pre-scope stores kept the first tenant's parent and kind for everyone.
            engine.branches["draft"].pop("scopes")
            for row in engine.merge_log:
                row.pop("tenant_id")
            engine._persist()
    with LocalMemoryEngine(path, read_only=True) as source:
        check(source)
    migrate_store(f"local:{path}", f"sqlite:{sqlite}", apply=True)
    with SqliteEngine(sqlite) as sql:
        check(sql)
    migrate_store(f"sqlite:{sqlite}", f"local:{back}", apply=True)
    with LocalMemoryEngine(back) as restored:
        check(restored)
        restored.discard("draft", tenant_id="green")
        assert "draft" not in restored.list_branches("green")
        assert "draft" in restored.list_branches("blue")


@pytest.mark.parametrize("apply", [False, True], ids=["preview", "apply"])
def test_cross_tenant_migration_refuses_to_guess_the_owner_of_an_old_report(tmp_path, apply):
    path, target = tmp_path / "memory.json", tmp_path / "new"
    with LocalMemoryEngine(path) as engine:
        for tenant in ("first", "second"):
            engine.branch("draft", tenant_id=tenant)
        engine.merge_log.append({"from_branch": "draft", "assertion_id_map": {"sensitive": "old"}})
        engine._persist()
    before = path.read_bytes()
    with pytest.raises(ValueError, match="no unique tenant"):
        migrate_store(f"local:{path}", f"sqlite:{target}", apply=apply)
    assert not target.exists() and path.read_bytes() == before


def _strict(export: dict) -> dict:
    """Exports as the engines give them; only the documented branch timestamp format may differ."""
    out = copy.deepcopy(export)
    for row in out["branches"]:
        row.pop("created_at", None)
    out.pop("tenants", None)  # the same rows again, per tenant
    return {key: sorted(value, key=lambda item: json.dumps(item, sort_keys=True)) if isinstance(value, list) else value
            for key, value in out.items() if key != "policy"}


def _assert_same_memory(source, target, view=lambda export: export) -> None:
    src, dst = view(source.export_all()), target.export_all()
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


@pytest.mark.parametrize("via_postgres", [False, True], ids=["files", "postgres"])
def test_withdrawn_and_expired_relationships_keep_their_history_across_migrations(tmp_path, request, via_postgres):
    start = datetime(2025, 3, 1, tzinfo=UTC)
    end = start + timedelta(days=1)
    linked = str(uuid4())
    source, local, dest = tmp_path / "source", tmp_path / "local.json", tmp_path / "dest"
    with SqliteEngine(source) as engine:
        cid = engine.append_evidence(Evidence("t", "owner", "user", "chat", "Travel plans.", created_at=start))
        for target in ("Paris", "Tokyo"):
            engine.add_relation(Relation("t", "Amal", "visits", target, valid_from=start, source_evidence_cids=[cid]))
        with engine._connect("t") as db:
            db.execute("UPDATE relations SET status='retracted' WHERE target='Paris'")
            db.execute("UPDATE relations SET expired_at=?, recorded_at=?, justification_id=?, weight=0.5 "
                       "WHERE target='Tokyo'", (end.isoformat(), start.isoformat(), linked))
    origin = f"sqlite:{source}"
    if via_postgres:
        dsn = request.getfixturevalue("pg_dsn")()
        migrate_store(origin, dsn, apply=True)
        origin = dsn
    migrate_store(origin, f"local:{local}", apply=True)
    migrate_store(f"local:{local}", f"sqlite:{dest}", apply=True)
    for engine in (LocalMemoryEngine(store_path=local), SqliteEngine(dest)):
        with engine:
            for at, expected in ((end, []), (start, ["Amal visits Tokyo"]), (end, [])):
                hits = engine.graph_ppr(["Amal"], 5, tenant_id="t", as_of=at, use_cache=True)
                assert [h.text for h in hits if h.kind == "relation"] == expected
    with SqliteEngine(dest) as sql:
        stored = sql._connect("t").execute("SELECT * FROM relations WHERE target='Tokyo'").fetchone()
        assert (stored["weight"], stored["justification_id"]) == (0.5, linked)
        assert (parse_dt(stored["recorded_at"]), parse_dt(stored["expired_at"])) == (start, end)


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


# --- PostgreSQL (each test gets a fresh database from MNEMOSYNE_POSTGRES_ADMIN_DSN, else _DSN; needs CREATEDB) ---

def _uuid_ids(ops: list[dict]) -> list[dict]:
    """Postgres keys assertions and relations by UUID; the chaos workload pins readable ids."""
    from uuid import NAMESPACE_URL, uuid5

    return [{**op, "id": str(uuid5(NAMESPACE_URL, op["id"]))} if "id" in op else op for op in ops]


@pytest.fixture
def pg_local_store(tmp_path: Path) -> Path:
    """The fixture store, minus what Postgres cannot hold: one assertion id on two branches."""
    store = tmp_path / "pgsrc" / "memory.json"
    engine = LocalMemoryEngine(store_path=store)
    original = H.build_workload
    try:
        # Local branches keep assertion ids, so branches and assertions go to different tenants.
        H.build_workload = lambda seed, tenant: _uuid_ids(original(
            seed, tenant=tenant, allow_branches=seed == 3, allow_assertions=seed != 3))
        _populate(engine)
    finally:
        H.build_workload = original
        engine.close()
    return store


def _pg_migration_view(export: dict, *, imported_at) -> dict:
    """Account for UUID users and the mandatory transaction time on imported relations."""
    from mnemosyne.ids import stable_uuid

    out = copy.deepcopy(export)
    for part in (out, *out.get("tenants", [])):
        for row in part.get("relations", []):
            row.setdefault("recorded_at", imported_at)
        for key in ("assertions", "preferences"):
            for row in part.get(key, []):
                if row.get("user_id") and not row.get("source_evidence_cids"):
                    row["user_id"] = stable_uuid("user", row["user_id"])
    return out


@pytest.fixture
def pg_dsn():
    psycopg = pytest.importorskip("psycopg")
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    base = os.environ.get("MNEMOSYNE_POSTGRES_ADMIN_DSN") or os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not base:
        pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
    made = []

    def fresh() -> str:
        name = f"mnemo_migrate_{uuid4().hex[:12]}"
        with psycopg.connect(base, autocommit=True) as admin:
            try:
                admin.execute(f'CREATE DATABASE "{name}"')
            except psycopg.errors.InsufficientPrivilege:
                pytest.skip("the Postgres test role cannot create databases (set MNEMOSYNE_POSTGRES_ADMIN_DSN)")
        made.append(name)
        dsn = make_conninfo(**{**conninfo_to_dict(base), "dbname": name})
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute((Path(__file__).resolve().parents[1] / "sql" / "schema.sql").read_text(encoding="utf-8"))
        return dsn

    yield fresh
    with psycopg.connect(base, autocommit=True) as admin:
        for name in made:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _pg_scalar(dsn: str, sql: str):
    import psycopg

    with psycopg.connect(dsn) as conn:
        return conn.execute(sql).fetchone()[0]


def test_postgres_read_marks_skip_vector_index_updates_and_legacy_prefixes_still_work(pg_dsn):
    import psycopg

    from mnemosyne.postgres_engine import PostgresEngine

    dsn, prefix = pg_dsn(), "a" * 64
    engine = PostgresEngine(dsn, require_safe_role=False)
    try:
        for session in ("first", "second"):
            engine.append_evidence(Evidence("t", "u", "user", "learning_turn", session,
                                           session_id=session, metadata={"prefix_hash": prefix}))
        with psycopg.connect(dsn) as db:
            # A spare page slot is guaranteed here. Count physical work, independent of elapsed time.
            db.execute("""UPDATE evidence SET metadata = metadata || '{"lifecycle":{"access_count":1}}'
                          WHERE content = 'first'""")
            assert db.execute("SELECT pg_stat_get_xact_tuples_hot_updated('evidence'::regclass)").fetchone() == (1,)
        assert engine._repeated_template("t", "u", "new", prefix)
        with psycopg.connect(dsn) as db:
            db.execute("UPDATE evidence SET metadata = metadata - 'prefix_hash' WHERE content = 'first'")
        assert not engine._repeated_template("t", "u", "new", prefix)
        with psycopg.connect(dsn) as db:
            # Reapply the schema to a populated table without the generated column.
            db.execute("ALTER TABLE evidence DROP COLUMN learning_prefix")
            db.execute("UPDATE evidence SET metadata = metadata || jsonb_build_object('prefix_hash', %s::text)",
                       (prefix,))
            db.execute((Path(__file__).resolve().parents[1] / "sql" / "schema.sql").read_text())
            assert not engine._column_exists(db.cursor(), "evidence", "learning_prefix")
        assert engine._repeated_template("t", "u", "new", prefix)
        assert not engine._repeated_template("t", "u", "second", prefix)
    finally:
        engine.close()


def test_local_to_postgres_to_sqlite_keeps_every_row(pg_local_store: Path, pg_dsn, tmp_path: Path) -> None:
    from mnemosyne.postgres_engine import PostgresEngine

    dsn = pg_dsn()
    plan = migrate_store(f"local:{pg_local_store}", dsn)
    assert plan["applied"] is False and plan["tenants"] == list(TENANTS)  # dry run by default
    lost = plan["not_carried"]["user_ids_resolved_from_evidence"]
    assert lost == sum(1 for row in LocalMemoryEngine(store_path=pg_local_store, read_only=True).export_all()["assertions"]
                       if not row["source_evidence_cids"])
    assert _pg_scalar(dsn, "SELECT count(*) FROM tenants") == 0
    assert plan["side_files"] == []  # a database holds no side files

    report = migrate_store(f"local:{pg_local_store}", dsn, apply=True)
    assert report["applied"] and report["rows"] == plan["rows"]
    with pytest.raises(ValueError, match="not empty"):
        migrate_store(f"local:{pg_local_store}", dsn, apply=True)

    source = LocalMemoryEngine(store_path=pg_local_store, read_only=True)
    pg = PostgresEngine(dsn)
    try:
        for tenant in TENANTS:  # the audit chain continues on Postgres itself, not only after a copy out
            provider = local_hmac_provider("test-only")
            chain = build_audit_chain(source.export_tenant(tenant)["audit_log"], tenant_id=tenant,
                                      provider_name="local-hmac", hmac_provider=provider)
            verify_audit_chain(chain, pg.export_tenant(tenant)["audit_log"], tenant_id=tenant, hmac_provider=provider)
        # A firing receipt still blocks the fired intention on the new backend.
        assert _pg_scalar(dsn, "SELECT count(*) FROM intention_firing_receipts_v2") == len(TENANTS)
    finally:
        pg.close()

    # Tenants and relations entered the database in the same transaction. Derive
    # the expected timestamp independently of the relation rows under test.
    imported_at = dt_to_json(_pg_scalar(dsn, "SELECT min(created_at) FROM tenants"))
    expected = partial(_pg_migration_view, imported_at=imported_at)
    sqlite_dir = tmp_path / "out" / "memory"
    assert migrate_store(dsn, f"sqlite:{sqlite_dir}", apply=True)["rows"] == plan["rows"]
    target = SqliteEngine(sqlite_dir)
    try:
        _assert_same_memory(source, target, expected)
        assert _raw(target) == _raw(source)
    finally:
        target.close()

    back = tmp_path / "back" / "memory.json"
    migrate_store(dsn, f"local:{back}", apply=True)
    _assert_same_memory(source, LocalMemoryEngine(store_path=back, read_only=True), expected)


def test_postgres_target_refuses_ids_it_cannot_hold_and_keeps_erasures(local_store: Path, pg_local_store: Path,
                                                                        pg_dsn) -> None:
    dsn = pg_dsn()
    with pytest.raises(ValueError, match="UUID"):  # the chaos ids ("as-3-2") and branch clones of one id
        migrate_store(f"local:{local_store}", dsn)
    assert _pg_scalar(dsn, "SELECT count(*) FROM tenants") == 0

    data = json.loads(pg_local_store.read_text())
    tomb = next(row for row in data["evidence"] if row["erased"] and row["tenant_id"] == TENANTS[1])  # no branches
    tomb.update(erased=False, content=SECRET)
    pg_local_store.write_text(json.dumps(data))
    assert migrate_store(str(pg_local_store), dsn, apply=True)["erased_evidence_skipped"] == 1
    assert _pg_scalar(dsn, f"SELECT count(*) FROM evidence WHERE content LIKE '%{SECRET}%'") == 0
    assert _pg_scalar(dsn, f"SELECT count(*) FROM audit_log WHERE diff::text LIKE '%{SECRET}%'") == 0


def test_postgres_migrated_audit_records_cannot_be_forged(pg_local_store: Path, pg_dsn) -> None:
    from mnemosyne.postgres_engine import MIGRATED_RECORD_KEY, PostgresEngine

    dsn = pg_dsn()
    migrate_store(f"local:{pg_local_store}", dsn, apply=True)
    pg = PostgresEngine(dsn)
    try:  # a caller's diff must not stand in for a migrated source record in the export
        pg.record_audit_event(TENANTS[1], "client", "signal", None, {MIGRATED_RECORD_KEY: {"op": "forged", "id": "x"}})
        ops = [row["op"] for row in pg.export_tenant(TENANTS[1])["audit_log"]]
        assert "signal" in ops and "forged" not in ops
    finally:
        pg.close()


def test_postgres_legacy_learning_table_rows_are_carried_to_their_tenant(pg_local_store: Path, pg_dsn,
                                                                        tmp_path: Path) -> None:
    import psycopg

    from mnemosyne.ids import stable_uuid
    from mnemosyne.learning import LearningSystem

    dsn = pg_dsn()
    migrate_store(f"local:{pg_local_store}", dsn, apply=True)
    tenant, stray = stable_uuid("tenant", TENANTS[1]), uuid4()
    with psycopg.connect(dsn, autocommit=True) as conn:  # pre-payload lessons PostgresRuntimeState never imported
        conn.execute("INSERT INTO tenants(id, name) VALUES (%s, 'renamed')", (stray,))  # no runtime maps to it
        for db, content in ((tenant, "Prefer the staging DSN."), (stray, "stray lesson")):
            conn.execute("SELECT set_config('mnemosyne.tenant_id', %s, false)", (str(db),))
            conn.execute("INSERT INTO lessons(tenant_id, lesson_type, content) VALUES (%s, 'tip', %s)", (db, content))
    out = tmp_path / "out" / "memory.json"

    report = migrate_store(dsn, f"local:{out}", apply=True)

    assert report["legacy_learning_table_rows"]["carried"] == {TENANTS[1]: 1}
    assert report["not_carried"]["legacy_learning_rows_without_a_tenant"] == 1  # skipped, never guessed
    assert "stray lesson" not in out.read_text()
    learning = LearningSystem(LocalMemoryEngine(store_path=out, read_only=True))
    learning.load_native(list(TENANTS))  # the target's learning writer upgrades the pending payload on read
    assert [(lesson.tenant_id, lesson.content) for lesson in learning.lessons.values()] == [
        (TENANTS[1], "Prefer the staging DSN.")]


def test_legacy_learning_rows_scrubbed_for_erasure_are_not_counted_as_carried(pg_local_store: Path, pg_dsn,
                                                                               tmp_path: Path) -> None:
    import psycopg

    from mnemosyne.ids import stable_uuid
    from mnemosyne.postgres_engine import _cid_list_to_bytes
    from mnemosyne.store_migrate import _read_local

    erased = next(row["evidence_cid"] for row in _read_local(pg_local_store)["deletion_log"]
                  if row["tenant_id"] == TENANTS[1] and row["erasure_mode"] == "tombstone_recompute")
    dsn = pg_dsn()
    migrate_store(f"local:{pg_local_store}", dsn, apply=True)
    tenant = stable_uuid("tenant", TENANTS[1])
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SELECT set_config('mnemosyne.tenant_id', %s, false)", (str(tenant),))
        for content, cids in (("Prefer the staging DSN.", []), ("Built on the erased note.", [erased])):
            conn.execute("INSERT INTO lessons(tenant_id, lesson_type, content, source_evidence_cids) "
                         "VALUES (%s, 'tip', %s, %s)", (tenant, content, _cid_list_to_bytes(cids)))
    out = tmp_path / "out" / "memory.json"

    report = migrate_store(dsn, f"local:{out}", apply=True)

    assert report["legacy_learning_table_rows"] == {"carried": {TENANTS[1]: 1}, "erased_rows_scrubbed": 1}
    assert "Prefer the staging DSN." in out.read_text() and "erased note" not in out.read_text()


# --- runtime side state (profile, learning pointer, gate cases, queue, metrics) ----------------------------------

def _write_runtime(store: Path) -> None:
    """Side state beside ``store``: a profile and latent profile per tenant, plus one entry built on evidence the
    store erased that the runtime never retracted; a gate case; a job per tenant and one citing the erased cid."""
    from mnemosyne.gate import RegressionCase
    from mnemosyne.queue import InProcessQueue
    from mnemosyne.runtime_state import RuntimeState
    from mnemosyne.store_migrate import _read_local
    from mnemosyne.user_model import LatentUserProfile, UserMemoryKind, UserModel, UserModelEntry

    erased = next(row["evidence_cid"] for row in _read_local(store)["deletion_log"]
                  if row["tenant_id"] == TENANTS[0] and row["erasure_mode"] == "tombstone_recompute")
    state, model, queue = RuntimeState.from_store_path(store), UserModel(), InProcessQueue()
    for tenant in TENANTS:
        model.add_entry(UserModelEntry(tenant_id=tenant, user_id="u", kind=UserMemoryKind.EXPLICIT_PREFERENCE,
                                       statement=f"Prefers tea ({tenant})."))
        model.set_latent_profile(LatentUserProfile(tenant_id=tenant, user_id="u", embedding=[0.5] * 1024,
                                                   summary="likes tea | source_cids=none"))
        queue.enqueue("consolidate", {"tenant_id": tenant})
    model.add_entry(UserModelEntry(tenant_id=TENANTS[0], user_id="u", kind=UserMemoryKind.IDENTITY, statement=SECRET,
                                   source_evidence_cids=[erased]))
    queue.enqueue("consolidate", {"tenant_id": TENANTS[0], "cids": [erased]})
    state.save_user_model(model)
    state.save_gate_cases([RegressionCase(id="g1", signature="sig", query="Where do I live?", expected_substring="Lisbon")])
    state.save_queue(queue)
    metrics = state.load_metrics()
    metrics.increment("captures", 3)
    state.save_metrics(metrics)


def _view(states: list) -> dict:
    """What runtime-state readers see: profile rows, latent profiles, gate cases, jobs and counters."""
    entries, latent, gates, jobs, counters = set(), set(), [], set(), {}
    for state in states:
        model = state.load_user_model()
        entries |= {(e.tenant_id, e.statement, e.status) for e in model.entries.values()}
        latent |= {(p.tenant_id, p.user_id, p.summary, len(p.embedding)) for p in model.latent_profiles.values()}
        gates.append(sorted(c.id for c in state.load_gate_cases()))
        jobs |= {(j.kind, json.dumps(j.payload, sort_keys=True)) for j in state.load_queue().jobs.values()}
        for name, value in state.load_metrics().snapshot().to_dict()["counters"].items():
            counters[name] = counters.get(name, 0) + value
    return {"entries": entries, "latent": latent, "gates": gates, "jobs": jobs, "counters": counters}


def _expected_view(gates: list) -> dict:
    from mnemosyne.user_model import ERASED_STATEMENT

    return {"entries": {*((t, f"Prefers tea ({t}).", "active") for t in TENANTS),
                        (TENANTS[0], ERASED_STATEMENT, "retracted")},  # retracted by the forget path's own scrub
            "latent": {(t, "u", "likes tea | source_cids=none", 1024) for t in TENANTS}, "gates": gates,
            "jobs": {("consolidate", json.dumps({"tenant_id": t})) for t in TENANTS}, "counters": {"captures": 3}}


def _local_runtime(store: Path):
    from mnemosyne.runtime_state import RuntimeState

    path = store.parent / f"{store.name}.runtime.json"
    assert SECRET not in path.read_text(encoding="utf-8")
    return RuntimeState(path)


def test_runtime_state_moves_between_local_and_sqlite_without_erased_state(local_store: Path, tmp_path: Path) -> None:
    _write_runtime(local_store)
    sqlite_dir, back = tmp_path / "dst" / "memory", tmp_path / "back" / "memory.json"

    plan = migrate_store(f"local:{local_store}", f"sqlite:{sqlite_dir}")
    assert plan["runtime_state"]["erased_rows_scrubbed"] == 2  # the entry and the job that cite erased evidence
    assert "runtime_state" not in plan["not_carried"] and "runtime_state" not in plan["side_files"]
    migrate_store(f"local:{local_store}", f"sqlite:{sqlite_dir}", apply=True)
    assert _view([_local_runtime(sqlite_dir)]) == _expected_view([["g1"]])

    migrate_store(f"sqlite:{sqlite_dir}", f"local:{back}", apply=True)
    assert _view([_local_runtime(back)]) == _expected_view([["g1"]])


def test_runtime_state_built_on_evidence_live_on_another_branch_is_kept(tmp_path: Path) -> None:
    from mnemosyne.runtime_state import RuntimeState
    from mnemosyne.user_model import UserMemoryKind, UserModel, UserModelEntry

    store = tmp_path / "src" / "memory.json"
    engine = LocalMemoryEngine(store_path=store)
    cid = engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat",
                                          content="I live in Lisbon."))
    engine.branch("exp", tenant_id="t")
    engine.forget("t", cid, branch="exp")  # forget scoped to one branch: main still holds the evidence
    engine.close()
    model = UserModel()
    model.add_entry(UserModelEntry(tenant_id="t", user_id="u", kind=UserMemoryKind.IDENTITY,
                                   statement="Lives in Lisbon.", source_evidence_cids=[cid]))
    RuntimeState.from_store_path(store).save_user_model(model)

    plan = migrate_store(f"local:{store}", f"sqlite:{tmp_path / 'dst' / 'memory'}")
    assert plan["runtime_state"]["erased_rows_scrubbed"] == 0  # as forget: the entry is still supported


def test_runtime_state_round_trips_through_postgres(pg_local_store: Path, pg_dsn, tmp_path: Path) -> None:
    from mnemosyne.postgres_runtime_state import PostgresRuntimeState

    _write_runtime(pg_local_store)
    dsn = pg_dsn()
    report = migrate_store(f"local:{pg_local_store}", dsn, apply=True)
    assert report["runtime_state"]["tenants"] == sorted([*TENANTS, "system"])
    assert "runtime_state" not in report["not_carried"]
    assert "runtime_state" not in report["not_carried"].get("side_files", [])
    # Each tenant's PostgresRuntimeState loads its own profile and jobs; the store-wide gate suite and metrics
    # are the system scope's alone, never copied into a tenant.
    assert _view([PostgresRuntimeState(dsn, tenant_id=t, require_safe_role=False) for t in (*TENANTS, "system")]) \
        == _expected_view([[], [], ["g1"]])
    assert _pg_scalar(dsn, f"SELECT count(*) FROM runtime_state WHERE payload::text LIKE '%{SECRET}%'") == 0
    assert _pg_scalar(dsn, "SELECT count(*) FROM user_latent WHERE embedding IS NOT NULL") == len(TENANTS)
    assert _pg_scalar(dsn, "SELECT count(*) FROM eval_cases WHERE origin = 'runtime_state'") == 1
    assert _pg_scalar(dsn, "SELECT count(*) FROM runtime_state r JOIN tenants t ON t.id = r.tenant_id "
                          "WHERE r.key IN ('gate_cases', 'metrics') AND t.name <> 'system'") == 0

    for target in (f"sqlite:{tmp_path / 'out' / 'memory'}", f"local:{tmp_path / 'back' / 'memory.json'}"):
        migrate_store(dsn, target, apply=True)
        assert _view([_local_runtime(Path(target.split(":", 1)[1]))]) == _expected_view([["g1"]])


def test_postgres_to_postgres_exports_identically(pg_local_store: Path, pg_dsn, tmp_path: Path) -> None:
    from mnemosyne.gate import RegressionCase
    from mnemosyne.postgres_engine import PostgresEngine
    from mnemosyne.postgres_runtime_state import PostgresRuntimeState
    from mnemosyne.store_migrate import _read_postgres

    first, second, third = pg_dsn(), pg_dsn(), pg_dsn()
    migrate_store(f"local:{pg_local_store}", first, apply=True)
    pg = PostgresEngine(first)
    try:  # Postgres's own rows beside the migrated ones: they export with the tenant's UUID and the table's shape
        for tenant in TENANTS:
            cid = pg.append_evidence(Evidence(tenant_id=tenant, user_id="u", actor="user", source_type="chat",
                                              content=f"native note ({tenant})"))
        pg.forget(TENANTS[1], cid, erasure_mode=ErasureMode.TOMBSTONE_RECOMPUTE)  # t-alpha's fixture receipts are stubs
    finally:
        pg.close()
    # A tenant that holds only runtime state (PostgresRuntimeState's default) keeps its name and its state.
    PostgresRuntimeState(first, require_safe_role=False).save_gate_cases(
        [RegressionCase(id="g1", signature="sig", query="Where do I live?", expected_substring="Lisbon")])

    migrate_store(first, second, apply=True)
    migrate_store(second, third, apply=True)
    # Through a Local store too: Postgres's own audit, deletion and merge rows come back in their Postgres form.
    local = tmp_path / "via" / "memory.json"
    migrate_store(first, f"local:{local}", apply=True)
    fourth = pg_dsn()
    migrate_store(f"local:{local}", fourth, apply=True)
    passthrough = [row["_postgres_native"] for key in ("audit_log", "deletion_log", "merge_log")
                   for row in json.loads(local.read_text())[key] if "_postgres_native" in row]
    assert passthrough and all(set(overlay) <= {"tenant_id", "id", "merged_at"} for overlay in passthrough)
    source = PostgresEngine(first)
    try:
        for dsn in (second, third, fourth):
            target = PostgresEngine(dsn)
            try:
                assert [t["tenant_id"] for t in target.export_all()["tenants"]] == sorted([*TENANTS, "system"])
                _assert_same_memory(source, target)
            finally:
                target.close()
            assert _read_postgres(dsn)["runtime_by_tenant"] == _read_postgres(first)["runtime_by_tenant"]
            assert PostgresRuntimeState(dsn, require_safe_role=False).load_gate_cases()[0].id == "g1"
    finally:
        source.close()


def test_store_wide_runtime_state_goes_to_the_system_scope_only() -> None:
    from mnemosyne.store_migrate import _runtime_join, _runtime_split

    gate = {"id": "g1", "signature": "sig", "query": "Where do I live?", "expected_substring": "Lisbon"}
    mine, unowned = {"id": "a", "payload": {"tenant_id": TENANTS[0]}}, {"id": "b", "payload": {"tenant_id": "gone"}}
    state = {"gate_cases": [gate], "metrics": {"counters": {"captures": 3}, "gauges": {}, "samples": {}},
             "queue": {"order": ["b", "a"], "jobs": [unowned, mine]}}

    split = _runtime_split(copy.deepcopy(state), list(TENANTS))

    # The gate suite, metrics and a job of no known tenant: the system scope's, not the first tenant's.
    assert split == {TENANTS[0]: {"queue": {"order": ["a"], "jobs": [mine]}},
                     "system": {"gate_cases": [gate], "metrics": state["metrics"],
                                "queue": {"order": ["b"], "jobs": [unowned]}}}
    assert _runtime_join(split) == state  # and back into one store-wide document


def test_tenant_gate_cases_keep_to_their_tenant_in_a_shared_local_store(pg_local_store: Path, pg_dsn,
                                                                         tmp_path: Path) -> None:
    from mnemosyne.gate import RegressionCase
    from mnemosyne.postgres_runtime_state import PostgresRuntimeState
    from mnemosyne.runtime_state import RuntimeState

    dsn = pg_dsn()
    migrate_store(f"local:{pg_local_store}", dsn, apply=True)
    PostgresRuntimeState(dsn, tenant_id=TENANTS[0], require_safe_role=False).save_gate_cases(
        [RegressionCase(id="mine", signature="sig", query="Where does alpha live?", expected_substring="Porto")])
    PostgresRuntimeState(dsn, tenant_id="system", require_safe_role=False).save_gate_cases(
        [RegressionCase(id="shared", signature="sig", query="Where is the office?", expected_substring="Lisbon")])
    out = tmp_path / "out" / "memory.json"

    report = migrate_store(dsn, f"local:{out}", apply=True)

    # A Local store has one store-wide suite: t-alpha's own case goes to its scope, never into that suite.
    assert "tenant_gate_cases" not in report["not_carried"]
    assert report["runtime_state"]["tenant_gate_cases"] == {TENANTS[0]: 1}
    loaded = {tenant: [case.id for case in RuntimeState.from_store_path(out, tenant_id=tenant).load_gate_cases()]
              for tenant in (*TENANTS, None)}
    assert loaded == {TENANTS[0]: ["shared", "mine"], TENANTS[1]: ["shared"], None: ["shared"]}

    alpha = RuntimeState.from_store_path(out, tenant_id=TENANTS[0])  # its own runtime edits its case in place
    alpha.save_gate_cases([*alpha.load_gate_cases(), RegressionCase(id="new", signature="s", query="q",
                                                                    expected_substring="x")])
    assert [case.id for case in RuntimeState.from_store_path(out, tenant_id=TENANTS[1]).load_gate_cases()] == [
        "shared", "new"]  # a new case joins the store-wide suite, as on any Local store
    assert "Porto" not in json.dumps(json.loads((out.parent / "memory.json.runtime.json").read_text())["gate_cases"])

    back = pg_dsn()  # and back to Postgres: each tenant's suite is its own again
    migrate_store(f"local:{out}", back, apply=True)
    cases = {tenant: [case.id for case in PostgresRuntimeState(back, tenant_id=tenant, require_safe_role=False)
                      .load_gate_cases()] for tenant in (*TENANTS, "system")}
    assert cases == {TENANTS[0]: ["mine"], TENANTS[1]: [], "system": ["shared", "new"]}


def test_a_tenant_save_never_takes_a_store_wide_gate_case_into_its_scope(tmp_path: Path) -> None:
    from mnemosyne.gate import RegressionCase
    from mnemosyne.runtime_state import RuntimeState

    def case(ident: str, expected: str) -> dict:
        return RegressionCase(id=ident, signature="s", query="q", expected_substring=expected).to_dict()

    store = tmp_path / "memory.json"
    (tmp_path / "memory.json.runtime.json").write_text(json.dumps({
        "gate_cases": [case("same", "shared")], "tenant_gate_cases": {"t-a": [case("same", "own"), case("mine", "x")]}}))
    alpha = RuntimeState.from_store_path(store, tenant_id="t-a")
    alpha.save_gate_cases(alpha.load_gate_cases())

    def served(tenant: str) -> list[tuple[str, str]]:
        return [(c.id, c.expected_substring) for c in RuntimeState.from_store_path(store, tenant_id=tenant).load_gate_cases()]

    assert served("t-b") == [("same", "shared")]  # still in the store-wide suite for every other tenant
    assert served("t-a") == [("same", "shared"), ("mine", "x")]
    assert json.loads((tmp_path / "memory.json.runtime.json").read_text())["tenant_gate_cases"] == {
        "t-a": [case("same", "own"), case("mine", "x")]}  # the shadowed copy stays as stored


def test_postgres_passthrough_never_restores_an_erasure_rekeyed_id() -> None:
    from mnemosyne.store_migrate import PG_NATIVE_KEY, _pg_native

    row = {"id": "fresh", "tenant_id": "t", "op": "working_promote", PG_NATIVE_KEY: {"tenant_id": "uuid-t", "id": 7}}
    assert _pg_native("audit_log", row) == {"id": "fresh", "tenant_id": "uuid-t", "op": "working_promote"}
    assert _pg_native("audit_log", {**row, "id": "7"})["id"] == 7  # unchanged: the native id comes back exactly


def _checkpointed_store(tmp_path: Path) -> tuple[Path, str]:
    """A Local store whose runtime state keeps its learning in the ``<runtime>.learning.json`` checkpoint."""
    from mnemosyne.learning import LearningSystem, Trajectory
    from mnemosyne.runtime_state import RuntimeState

    store = tmp_path / "src" / "memory.json"
    engine = LocalMemoryEngine(store_path=store)
    engine.append_evidence(Evidence(tenant_id="t", user_id="u", actor="user", source_type="chat", content="Hi."))
    engine.close()
    learning = LearningSystem(LocalMemoryEngine())  # an ephemeral engine: saving it creates the checkpoint
    trajectory = learning.log_trajectory(Trajectory(tenant_id="t", user_id="u", session_id="s", task="Deploy.",
                                                    steps=[], outcome="success", reward=1.0, memory_version="v"))
    RuntimeState.from_store_path(store).save_learning(learning)
    learning.engine.close()
    assert set(json.loads((store.parent / "memory.json.runtime.json").read_text())["learning"]) == {
        "engine_tenants", "engine_path"}
    return store, trajectory


def test_learning_checkpoint_moves_with_the_runtime_state(tmp_path: Path) -> None:
    from mnemosyne.learning import LearningSystem
    from mnemosyne.runtime_state import RuntimeState

    store, trajectory = _checkpointed_store(tmp_path)
    for target in (f"sqlite:{tmp_path / 'sq' / 'memory'}", f"local:{tmp_path / 'lo' / 'memory.json'}"):
        report = migrate_store(f"local:{store}", target, apply=True)
        assert report["runtime_state"]["learning_checkpoint"] == "copied"
        runtime = RuntimeState.from_store_path(target.split(":", 1)[1])
        loaded = runtime.load_learning(LearningSystem(LocalMemoryEngine()))
        assert list(loaded.trajectories) == [trajectory] and loaded.trajectories[trajectory].task == "Deploy."
        loaded.engine.close()
        with pytest.raises(ValueError, match="side files already exist"):  # a stale checkpoint is never adopted
            (runtime.path.parent / "other.json.runtime.json.learning.json").write_text("{}")
            migrate_store(f"local:{store}", f"local:{runtime.path.parent / 'other.json'}")


def test_missing_learning_checkpoint_fails_soft(tmp_path: Path, caplog) -> None:
    from mnemosyne.learning import LearningSystem
    from mnemosyne.runtime_state import RuntimeState

    store, _ = _checkpointed_store(tmp_path)
    (store.parent / "memory.json.runtime.json.learning.json").unlink()
    target = tmp_path / "dst" / "memory"

    report = migrate_store(f"local:{store}", f"sqlite:{target}", apply=True)

    assert "missing" in report["not_carried"]["learning_checkpoint"]
    with caplog.at_level("ERROR"):
        loaded = RuntimeState.from_store_path(target).load_learning(LearningSystem(LocalMemoryEngine()))
    assert loaded.trajectories == {} and "memory.runtime.json.learning.json" in caplog.text


def test_learning_checkpoint_merges_into_postgres(tmp_path: Path, pg_dsn) -> None:
    from mnemosyne.learning import LearningSystem
    from mnemosyne.postgres_runtime_state import PostgresRuntimeState

    store, trajectory = _checkpointed_store(tmp_path)
    dsn = pg_dsn()

    report = migrate_store(f"local:{store}", dsn, apply=True)

    assert report["runtime_state"]["learning_checkpoint"] == "merged"
    loaded = PostgresRuntimeState(dsn, tenant_id="t", require_safe_role=False).load_learning(
        LearningSystem(LocalMemoryEngine()))
    assert list(loaded.trajectories) == [trajectory]
