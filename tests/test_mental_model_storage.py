"""Advisory model storage has durable, isolated compare-and-swap semantics."""

import json
from concurrent.futures import ThreadPoolExecutor
import os
from threading import Barrier, Event
from uuid import uuid4
from typing import Any

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.mental_model_storage import MentalModelConflict
from mnemosyne.models import Evidence
from mnemosyne.postgres_engine import PostgresEngine
from mnemosyne.sqlite_engine import SqliteEngine
from tests.records import trace_sql


@pytest.fixture(params=["local", "sqlite"])
def engine(request: Any, tmp_path: Any):
    if request.param == "postgres":
        if not (dsn := os.environ.get("MNEMOSYNE_POSTGRES_DSN")):
            pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
        value = PostgresEngine(dsn)
    else:
        value = LocalMemoryEngine(store_path=tmp_path / "store.json") if request.param == "local" else SqliteEngine(tmp_path / "store")
    yield value
    value.close()


def record(tenant: str = "t", model: str = "m", branch: str = "main") -> dict[str, Any]:
    return {"tenant_id": tenant, "branch": branch, "model_id": model, "owner_id": "owner",
            "name": "Launch", "question": "Where is launch?", "scope": {"tags": ["launch"]},
            "created_at": "2026-10-22T00:00:00+00:00", "updated_at": "2026-10-22T00:00:00+00:00",
            "status": "ready", "answer": {"text": "silver raven destination", "citations": []},
            "corpus_fingerprint": "abc", "revisions": [], "source_evidence_cids": []}


def test_create_update_delete_and_conflicts(engine: Any):
    saved = engine.save_mental_model_record("t", "m", record())
    assert saved["version"] == 1
    with pytest.raises(MentalModelConflict):
        engine.save_mental_model_record("t", "m", record())
    saved["name"] = "Revised"
    updated = engine.save_mental_model_record("t", "m", saved, expected_version=1)
    assert updated["version"] == 2
    with pytest.raises(MentalModelConflict):
        engine.save_mental_model_record("t", "m", saved, expected_version=1)
    with pytest.raises(MentalModelConflict):
        engine.delete_mental_model_record("t", "m", expected_version=1)
    assert engine.delete_mental_model_record("t", "m", expected_version=2)
    assert not engine.delete_mental_model_record("t", "m", expected_version=2)
    with pytest.raises(MentalModelConflict):
        engine.save_mental_model_record("t", "m", saved, expected_version=2)


def test_copies_and_scope_are_detached(engine: Any):
    source = record()
    saved = engine.save_mental_model_record("t", "m", source)
    source["scope"]["tags"].append("bad")
    saved["answer"]["text"] = "bad"
    rows = engine.list_mental_model_records("t")
    rows[0]["scope"]["tags"].clear()
    current = engine.get_mental_model_record("t", "m")
    assert current["scope"] == {"tags": ["launch"]}
    assert current["answer"]["text"] == "silver raven destination"
    assert engine.get_mental_model_record("other", "m") is None
    assert engine.get_mental_model_record("t", "m", "other") is None
    assert engine.list_mental_model_records("other") == []
    current["owner_id"] = "intruder"
    with pytest.raises(ValueError, match="immutable"):
        engine.save_mental_model_record("t", "m", current, expected_version=1)


@pytest.mark.parametrize("value", [True, 0, -1, "1", 1.5])
def test_invalid_expected_versions_are_rejected(engine: Any, value: Any):
    with pytest.raises(ValueError):
        engine.save_mental_model_record("t", "m", record(), expected_version=value)
    with pytest.raises(ValueError):
        engine.delete_mental_model_record("t", "m", expected_version=value)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), {1: "numeric key"}, (1, 2)])
def test_non_json_values_are_rejected(engine: Any, value: Any):
    source = record()
    source["scope"]["bad"] = value
    with pytest.raises(ValueError):
        engine.save_mental_model_record("t", "m", source)
    assert engine.get_mental_model_record("t", "m") is None


@pytest.mark.parametrize("engine", ["local", "sqlite", "postgres"], indirect=True)
@pytest.mark.parametrize("version", [None, 1], ids=["create", "update"])
def test_only_one_concurrent_model_publication_wins(engine, version):
    tenant = f"model-race-{uuid4()}"
    if version:
        engine.save_mental_model_record(tenant, "m", record(tenant))
    ready = Barrier(2, timeout=10)

    def publish(name):
        ready.wait()
        try:
            engine.save_mental_model_record(tenant, "m", {**record(tenant), "name": name}, expected_version=version)
            return name
        except MentalModelConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winner, = filter(None, pool.map(publish, ["one", "two"]))
    row = engine.get_mental_model_record(tenant, "m")
    assert (row["name"], row["version"]) == (winner, (version or 0) + 1)
    row["scope"]["tags"].clear()
    with trace_sql(engine, tenant) as statements, pytest.raises(MentalModelConflict):
        engine.save_mental_model_record(tenant, "m", record(tenant), expected_version=version)
    assert not any(sql.lstrip().upper().startswith(("UPDATE MENTAL_MODELS", "INSERT INTO MENTAL_MODELS",
                                                  "DELETE FROM MENTAL_MODELS")) for sql in statements)
    assert engine.get_mental_model_record(tenant, "m") == {**row, "scope": {"tags": ["launch"]}}


def test_records_are_raw_export_only_and_never_retrieved(engine: Any):
    engine.save_mental_model_record("t", "m", record())
    raw = engine.export_tenant("t")
    assert raw["mental_models"][0]["answer"]["text"] == "silver raven destination"
    raw["mental_models"][0]["answer"]["text"] = "bad"
    assert engine.get_mental_model_record("t", "m")["answer"]["text"] != "bad"
    scoped = engine.export_tenant_filtered("t", {"tenant_id": "t", "user_id": "owner", "role": "reader"})
    assert not scoped.get("mental_models")
    assert "silver raven destination" not in json.dumps(scoped)
    assert not engine.retrieve("silver raven destination", "t").hits
    assert engine.export_all()["mental_models"][0]["model_id"] == "m"


@pytest.mark.parametrize("engine", ["local", "sqlite", "postgres"], indirect=True)
@pytest.mark.parametrize("partial", [False, True], ids=["published", "legacy-claim"])
def test_forget_removes_answer_and_invalidates_old_writer(engine, partial):
    tenant = f"mental-{uuid4()}"
    def add(text):
        return engine.append_evidence(Evidence(tenant, "owner", "user", "episode", text))

    cid, other = add("source"), add("other")
    source = record(tenant)
    source.update(source_evidence_cids=[other] if partial else [other, cid],
                  dependent_cids=[] if partial else [cid], dependent_entities=["raven"],
                  dependent_predicates=["travels"], source_revision=2, policy_sha256="policy")
    source["answer"]["claims"] = [{"spans": [{"cid": cid, "quote": "source"}]}]
    engine.save_mental_model_record(tenant, "m", source)
    engine.forget(tenant, cid)
    with pytest.raises(MentalModelConflict):
        engine.save_mental_model_record(tenant, "m", source, expected_version=1)
    saved = engine.get_mental_model_record(tenant, "m")
    assert saved["version"] == 2
    replayed = engine.save_mental_model_record(tenant, "m", source, expected_version=2)
    assert replayed["version"] == 3 and engine.get_mental_model_record(tenant, "m") == replayed
    for row in (saved, replayed):
        assert row["answer"] is None and row["status"] == "stale"
        assert row["corpus_fingerprint"] is None and not row.get("source_revision") and not row.get("policy_sha256")
        assert all(text not in json.dumps(row) for text in (cid, "raven", "travels"))
    assert "silver raven destination" not in json.dumps(engine.export_tenant(tenant))


@pytest.mark.parametrize("invalid", [42, "cid", [""], [None], [["nested"]]])
def test_invalid_model_dependencies_fail_before_write(engine, invalid):
    with pytest.raises(ValueError, match="dependent_cids"):
        engine.save_mental_model_record("t", "m", {**record(), "dependent_cids": invalid})
    assert engine.get_mental_model_record("t", "m") is None


def test_discard_purges_only_branch_records(engine: Any):
    engine.branch("scratch", tenant_id="t")
    engine.save_mental_model_record("t", "m", record())
    engine.save_mental_model_record("t", "m", record(branch="scratch"), branch="scratch")
    engine.discard("scratch", tenant_id="t")
    assert engine.get_mental_model_record("t", "m", "scratch") is None
    assert engine.get_mental_model_record("t", "m") is not None


def test_branch_discard_keeps_other_tenant_model_editable(engine: Any):
    for tenant in ("t", "other"):
        engine.branch("scratch", tenant_id=tenant)
        engine.save_mental_model_record(tenant, "m", record(tenant=tenant, branch="scratch"), branch="scratch")
    engine.discard("scratch", tenant_id="t")
    other = engine.get_mental_model_record("other", "m", "scratch")
    updated = engine.save_mental_model_record("other", "m", other, branch="scratch", expected_version=1)
    assert updated["version"] == 2


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_restart_preserves_record(tmp_path: Any, backend: str):
    path = tmp_path / ("store.json" if backend == "local" else "store")
    make = (lambda: LocalMemoryEngine(store_path=path)) if backend == "local" else (lambda: SqliteEngine(path))
    first = make()
    saved = first.save_mental_model_record("t", "m", record())
    first.close()
    second = make()
    try:
        assert second.get_mental_model_record("t", "m") == saved
    finally:
        second.close()


def test_sqlite_other_connection_detects_stale_version(tmp_path: Any):
    first, second = SqliteEngine(tmp_path), SqliteEngine(tmp_path)
    try:
        first.save_mental_model_record("t", "m", record())
        old = second.get_mental_model_record("t", "m")
        first.save_mental_model_record("t", "m", old, expected_version=1)
        with pytest.raises(MentalModelConflict):
            second.save_mental_model_record("t", "m", old, expected_version=1)
        assert second.get_mental_model_record("t", "m")["version"] == 2
    finally:
        first.close()
        second.close()


def test_local_raw_export_can_be_restored(tmp_path: Any):
    source = LocalMemoryEngine()
    try:
        value = record()
        value["scope"]["literal"] = {"$mnemosyne:literal": {"keep": "this shape"}}
        saved = source.save_mental_model_record("t", "m", value)
        path = tmp_path / "restored.json"
        path.write_text(source.to_json())
        restored = LocalMemoryEngine(store_path=path)
        try:
            assert restored.get_mental_model_record("t", "m") == saved
        finally:
            restored.close()
    finally:
        source.close()


def test_local_canary_discard_purges_advisory_models():
    engine = LocalMemoryEngine()
    try:
        engine.branch("canary", kind="canary", tenant_id="t")
        engine.save_mental_model_record("t", "m", record(branch="canary"), branch="canary")
        engine.discard("canary", tenant_id="t")
        assert engine.get_mental_model_record("t", "m", "canary") is None
    finally:
        engine.close()


def test_failed_local_persistence_rolls_back_model_write(tmp_path: Any, monkeypatch: Any):
    engine = LocalMemoryEngine(store_path=tmp_path / "store.json")
    try:
        initial = engine.save_mental_model_record("t", "m", record())

        def fail() -> None:
            raise OSError("simulated disk failure")

        monkeypatch.setattr(engine, "_persist", fail)
        with pytest.raises(OSError):
            engine.save_mental_model_record("t", "m", initial, expected_version=1)
        assert engine.get_mental_model_record("t", "m") == initial
        with pytest.raises(OSError):
            engine.delete_mental_model_record("t", "m", expected_version=1)
        assert engine.get_mental_model_record("t", "m") == initial
    finally:
        engine.close()


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_erasure_is_durable_and_preserves_other_tenant(tmp_path: Any, backend: str):
    path = tmp_path / ("store.json" if backend == "local" else "store")
    make = (lambda: LocalMemoryEngine(store_path=path)) if backend == "local" else (lambda: SqliteEngine(path))
    engine = make()
    try:
        cid = engine.append_evidence(Evidence(tenant_id="t", user_id="owner", actor="user", source_type="episode", content="source"))
        engine.save_mental_model_record("t", "m", record())
        engine.save_mental_model_record("other", "m", record(tenant="other"))
        engine.forget("t", cid)
    finally:
        engine.close()
    restored = make()
    try:
        assert restored.get_mental_model_record("t", "m")["answer"] is None
        assert restored.get_mental_model_record("other", "m")["answer"]["text"] == "silver raven destination"
    finally:
        restored.close()


def test_model_guard_keeps_source_snapshot_stable_through_publication(engine: Any, tmp_path: Any):
    """A final source read and publication exclude competing source writes."""
    cid = engine.append_evidence(Evidence(tenant_id="t", user_id="owner", actor="user", source_type="episode", content="source"))
    engine.save_mental_model_record("t", "m", record())
    other = SqliteEngine(engine.root_dir) if isinstance(engine, SqliteEngine) else engine
    other.get_evidence("t", cid)  # Initialize the second SQL connection before the lock.
    attempted, finished = Event(), Event()

    def tighten():
        attempted.set()
        other.backfill_evidence_privacy("t", cid, ["secret"])
        finished.set()

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with engine.mental_model_guard("t"):
                before = engine.export_tenant("t")["evidence"]
                pending = pool.submit(tighten)
                assert attempted.wait(2)
                assert not finished.wait(0.1)
                current = engine.get_mental_model_record("t", "m")
                saved = engine.save_mental_model_record("t", "m", current, expected_version=1)
                assert saved["version"] == 2
                assert engine.export_tenant("t")["evidence"] == before
                assert engine.get_mental_model_record("t", "m") == saved
            pending.result(timeout=3)
        assert finished.is_set()
        assert engine.get_evidence("t", cid).sensitivity > 0
        with engine.mental_model_guard("t"):
            assert engine.delete_mental_model_record("t", "m", expected_version=2)
        assert engine.get_mental_model_record("t", "m") is None
    finally:
        if other is not engine:
            other.close()


def test_sqlite_model_guard_rolls_back_publication_on_error(tmp_path: Any):
    engine = SqliteEngine(tmp_path / "store")
    try:
        before = engine.save_mental_model_record("t", "m", record())
        with pytest.raises(RuntimeError, match="failed view"):
            with engine.mental_model_guard("t"):
                engine.save_mental_model_record("t", "m", before, expected_version=1)
                assert engine.get_mental_model_record("t", "m")["version"] == 2
                raise RuntimeError("failed view")
        assert engine.get_mental_model_record("t", "m") == before
        with pytest.raises(RuntimeError, match="failed delete"):
            with engine.mental_model_guard("t"):
                engine.delete_mental_model_record("t", "m", expected_version=1)
                raise RuntimeError("failed delete")
        assert engine.get_mental_model_record("t", "m") == before
    finally:
        engine.close()


def test_sqlite_model_guard_does_not_adopt_unrelated_transaction(tmp_path: Any):
    engine = SqliteEngine(tmp_path / "store")
    try:
        conn = engine._connect("t")
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(RuntimeError, match="transaction"):
            with engine.mental_model_guard("t"):
                pytest.fail("unrelated transaction was adopted")
        assert conn.in_transaction
        conn.rollback()
        with engine.mental_model_guard("t"):
            engine.save_mental_model_record("t", "m", record())
        assert engine.get_mental_model_record("t", "m")["version"] == 1
    finally:
        engine.close()


@pytest.mark.parametrize("corrupt", [{"claims": 9}, {"claims": [{"evidence_cids": False, "spans": 3}]}])
def test_malformed_legacy_claim_does_not_block_forget(engine, corrupt):
    cid = engine.append_evidence(Evidence("t", "owner", "user", "episode", "source"))
    source = {**record(), "answer": corrupt, "source_evidence_cids": [cid]}
    engine.save_mental_model_record("t", "m", source)
    engine.forget("t", cid)
    assert engine.get_mental_model_record("t", "m")["answer"] is None


@pytest.mark.parametrize("engine", ["local", "sqlite", "postgres"], indirect=True)
def test_model_mutations_change_public_watermark_without_invalidating_sources(engine):
    from mnemosyne.mental_models import AnswerReadContext, MentalModelService

    tenant = f"model-token-{uuid4()}"
    context = AnswerReadContext(tenant, user_id="owner", role="agent")
    service = MentalModelService(engine)
    model_id = service.create(context, "Launch", "When is the launch?")["model_id"]
    published = service.mutation_watermark(context)
    revision = engine.mental_model_source_revision(tenant)
    assert service.mutation_watermark(context) == published
    service.update(context, model_id, name="Deployment")
    updated = service.mutation_watermark(context)
    assert updated != published
    service.delete(context, model_id)
    assert service.mutation_watermark(context) not in (published, updated)
    assert engine.mental_model_source_revision(tenant) == revision


@pytest.mark.parametrize("engine", ["local", "sqlite", "postgres"], indirect=True)
def test_default_tool_list_loads_only_the_owner_once_and_respects_saved_ceilings(engine, monkeypatch):
    from mnemosyne.mcp_tools import MemoryTools
    from mnemosyne.mental_models import AnswerReadContext, MentalModelService

    tenant = f"model-owner-{uuid4()}"
    service, tools = MentalModelService(engine), MemoryTools(engine)
    def create(title, owner="alice", **scope):
        ctx = AnswerReadContext(tenant, user_id=owner, role="agent", **scope)
        return service.create(ctx, title, "Where is the launch?")["model_id"]

    tight = create("restricted", max_trust_tier=0)
    default = create("default")
    standard = create("standard", max_trust_tier=1)
    create("research", purpose=("research",))
    create("not Alice", owner="bob")
    scans = []
    read = engine.list_mental_model_records

    def tracked(tenant, branch, *, owner_id=None):
        rows = read(tenant, branch) if owner_id is None else read(tenant, branch, owner_id=owner_id)
        scans.append([row["owner_id"] for row in rows])
        return rows

    monkeypatch.setattr(engine, "list_mental_model_records", tracked)
    visible = tools.mental_model_list(tenant, "alice")
    assert [row["model_id"] for row in visible] == [default, tight, standard]
    assert scans == [["alice"] * 4]
    assert [r["model_id"] for r in tools.mental_model_list(tenant, "alice", max_trust_tier=0)] == [tight]
    assert tools.mental_model_list(tenant, "unknown") == [] and scans[-1] == []


def test_scoped_listing_does_not_scan_another_owners_models(tmp_path):
    with SqliteEngine(tmp_path) as engine:
        own = engine.save_mental_model_record("t", "m", record())
        conn = engine._connect("t")

        def cost():
            steps = 0

            def progress():
                nonlocal steps
                steps += 1
                return 0

            conn.set_progress_handler(progress, 1)
            try:
                assert engine.list_mental_model_records("t", owner_id="owner") == [own]
            finally:
                conn.set_progress_handler(None, 0)
            return steps

        before = cost()
        with conn:
            conn.executemany(
                "INSERT INTO mental_models(tenant_id,branch,model_id,version,record) VALUES('t','main',?,1,?)",
                ((str(i), json.dumps({**own, "model_id": str(i), "owner_id": "other"})) for i in range(500)),
            )
        assert cost() <= before + 50


def test_owner_filter_survives_upgrade_on_the_same_publication_connection():
    from mnemosyne.postgres_engine import bind_tenant

    if not (dsn := os.environ.get("MNEMOSYNE_POSTGRES_ADMIN_DSN")):
        pytest.skip("A schema owner is required to create a temporary legacy table")
    tenant = f"model-upgrade-{uuid4()}"
    own = {**record(tenant), "version": 1}
    with PostgresEngine(dsn) as engine, engine.mental_model_guard(tenant):
        with engine._active_mental_model_connection(tenant).cursor() as cur:
            db_tenant = bind_tenant(cur, tenant, create=True)
            # Simulate the migration in a private, transaction-local table.
            cur.execute("CREATE TEMP TABLE mental_models (tenant_id UUID, branch TEXT, model_id TEXT, record JSONB) "
                        "ON COMMIT DROP")
            for row in (own, {**own, "owner_id": "elsewhere", "model_id": "m2"}):
                cur.execute("INSERT INTO pg_temp.mental_models VALUES (%s, 'main', %s, %s)",
                            (db_tenant, row["model_id"], engine._jsonb(row)))
            assert engine.list_mental_model_records(tenant, owner_id="owner") == [own]
            cur.execute("ALTER TABLE pg_temp.mental_models ADD COLUMN model_owner text "
                        "GENERATED ALWAYS AS (record->>'owner_id') STORED")
            assert engine.list_mental_model_records(tenant, owner_id="owner") == [own]
            assert engine.list_mental_model_records(tenant, owner_id="missing") == []
