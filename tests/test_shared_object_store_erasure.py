"""Forget, residue and gate discards on an object store other stores share.

Content-addressed bytes another store holds live stay (reported, no content); bytes no store can yet be judged
for wait on the object store's pending-shred list, which residue-cleanup retries. A Postgres store is recorded by
the database its live connection reached.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from pathlib import Path

import pytest

from mnemosyne.backup import backup_store
from mnemosyne.mcp_server import MnemosyneMcpServer
from mnemosyne.residue import residue_cleanup

USER = "owner"
RUN = uuid.uuid4().hex.encode()  # a shared Postgres database outlives a run: its payloads must not recur


def _dsn():
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
    pytest.importorskip("psycopg")
    return dsn


def _server(backend, tmp_path, objects=None):
    """The store under test: ``tmp_path/data`` with its objects in ``tmp_path/data/objects``."""
    objects = str(objects or tmp_path / "data" / "objects")
    if backend == "postgres":
        return MnemosyneMcpServer(backend="postgres", postgres_dsn=_dsn(), object_store=objects)
    store = tmp_path / "data" / ("memory" if backend == "sqlite" else "store.json")
    return MnemosyneMcpServer(backend=backend, store_path=str(store), object_store=objects)


def _tenant(backend):
    return f"shared-{uuid.uuid4().hex[:12]}" if backend == "postgres" else "personal"


def _ingest(tools, tenant, payload, branch="main"):
    return tools.ingest(tenant, USER, "user", "file", data=payload, media_type="application/octet-stream",
                        modality="file", branch=branch)["cid"]


def _object(objects, payload):
    return Path(objects) / (cid := hashlib.sha256(payload).hexdigest())[:2] / cid


def _neighbour(tmp_path, payload):
    """Another store, in another folder, configured with the same object store: it holds ``payload`` live."""
    other = MnemosyneMcpServer(backend="local", store_path=str(tmp_path / "other" / "store.json"),
                               object_store=str(tmp_path / "data" / "objects"))
    _ingest(other.tools, "personal", payload)
    other.close()
    return str((tmp_path / "other" / "store.json").resolve())


def _bogus_postgres(objects, tmp_path):
    objects.register_store({"backend": "postgres", "host": str(tmp_path / "no-socket"), "port": "1",
                            "dbname": "elsewhere", "user": "reader"})


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_forget_keeps_bytes_another_store_holds_live_and_reports_it(tmp_path, backend):
    payload, own = RUN + b"a scan two stores hold " * 300, RUN + b"a scan only this store holds " * 300
    other = _neighbour(tmp_path, payload)
    server = _server(backend, tmp_path)
    tools, tenant = server.tools, _tenant(backend)
    objects = tools.ingestion.object_store
    try:
        shared_cid, own_cid = _ingest(tools, tenant, payload), _ingest(tools, tenant, own)

        result = tools.forget(tenant, shared_cid)
        assert result["erased"] and tools.engine.get_evidence(tenant, shared_cid, "main") is None
        assert result["retained_shared_with_other_store"] == {"count": 1, "stores": [other]}
        assert result["branch_results"]["main"]["object_shred"]["reason"] == "retained_shared_with_other_store"
        assert "a scan two stores hold" not in json.dumps(result)  # store identities only, never content
        assert _object(objects.root, payload).is_file()

        result = tools.forget(tenant, own_cid)  # nobody else holds these bytes: shredded as before
        assert "retained_shared_with_other_store" not in result and not _object(objects.root, own).exists()
    finally:
        server.close()


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_forget_still_scrubs_this_stores_backups_of_bytes_another_store_holds(tmp_path, backend):
    payload = RUN + b"a scan two stores hold " * 300
    _neighbour(tmp_path, payload)
    server = _server(backend, tmp_path)
    tools = server.tools
    cid = _ingest(tools, "personal", payload)
    store = tmp_path / "data" / ("memory" if backend == "sqlite" else "store.json")
    backup = backup_store(backend, store)["backup"]
    digest = hashlib.sha256(payload).hexdigest()
    assert any(p.name == digest for p in Path(backup).rglob("*"))

    result = tools.forget("personal", cid)
    server.close()

    assert result["retained_shared_with_other_store"]["count"] == 1
    assert result["backups"]["scrubbed"] == 1 and not any(p.name == digest for p in Path(backup).rglob("*"))
    assert _object(tmp_path / "data" / "objects", payload).is_file()


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_forget_with_an_unreadable_store_erases_now_and_leaves_the_bytes_pending(tmp_path, backend):
    payload = RUN + b"a scan an unreadable store might hold " * 300
    server = _server(backend, tmp_path)
    tools, tenant = server.tools, _tenant(backend)
    objects = tools.ingestion.object_store
    try:
        cid = _ingest(tools, tenant, payload)
        _bogus_postgres(objects, tmp_path)

        result = tools.forget(tenant, cid)

        assert result["erased"] and tools.engine.get_evidence(tenant, cid, "main") is None
        assert result["pending_shred"]["count"] == 1
        assert result["pending_shred"]["unreadable_object_stores"] == [
            f"postgres host={tmp_path / 'no-socket'} port=1 dbname=elsewhere user=reader"]
        assert list(objects.pending_shreds().values()) == [objects.uri_prefix + hashlib.sha256(payload).hexdigest()]
    finally:
        server.close()


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_residue_retries_pending_shreds_once_every_store_can_be_read(tmp_path, backend):
    payload, kept = RUN + b"a scan an unreadable store might hold " * 300, RUN + b"a scan the other store re-ingests " * 300
    server = _server(backend, tmp_path)
    tools = server.tools
    objects = tools.ingestion.object_store
    cid, kept_cid = _ingest(tools, "personal", payload), _ingest(tools, "personal", kept)
    _bogus_postgres(objects, tmp_path)
    tools.forget("personal", cid)
    tools.forget("personal", kept_cid)
    assert len(objects.pending_shreds()) == 2

    report = residue_cleanup(tools.engine, apply=True, skip_compaction=True, object_store=objects)
    assert report["counts"]["pending_shreds"] == 2 and report["after"]["pending_shreds"] == 2 and not report["ok"]
    assert _object(objects.root, payload).is_file()

    (key,) = [k for k, e in objects.registered_stores().items() if e["backend"] == "postgres"]
    objects.unregister_store(key)
    _neighbour(tmp_path, kept)  # meanwhile another store took the same bytes in, live
    report = residue_cleanup(tools.engine, apply=True, skip_compaction=True, object_store=objects)
    server.close()

    assert report["counts"]["pending_shreds"] == 2 and report["after"]["pending_shreds"] == 0
    assert not _object(objects.root, payload).exists() and _object(objects.root, kept).is_file()
    assert objects.pending_shreds() == {}


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_residue_erased_objects_keeps_bytes_another_store_holds_live(tmp_path, backend):
    payload = RUN + b"a scan an older forget left " * 300
    server = _server(backend, tmp_path)
    tools = server.tools
    objects = tools.ingestion.object_store
    cid = _ingest(tools, "personal", payload)
    tools.engine.forget(tenant_id="personal", cid=cid, branch="main")  # below the facade: the bytes stay
    assert _object(objects.root, payload).is_file()
    _neighbour(tmp_path, payload)

    report = residue_cleanup(tools.engine, apply=True, skip_compaction=True, object_store=objects)
    assert report["counts"]["erased_objects"] == 0 and _object(objects.root, payload).is_file()

    (tmp_path / "other" / "store.json").unlink()  # its owner deleted the other store
    report = residue_cleanup(tools.engine, apply=True, skip_compaction=True, object_store=objects)
    server.close()
    assert report["counts"]["erased_objects"] == 1 and not _object(objects.root, payload).exists()


# -- the promotion gate always completes its discard ----------------------------------------------------------


def _canary(tools, tenant, payload):
    from mnemosyne.gate import Candidate, PromotionGate

    candidate = Candidate(id="c1", kind="lesson", signature="s", description="d", branch="canary-c1",
                          source_evidence_cids=[])

    def apply_candidate(engine, branch):
        _ingest(tools, tenant, payload, branch=branch)

    return PromotionGate(tools.engine, []).evaluate(tenant, candidate, apply_candidate)


def _branch_rows(tools, tenant, branch):
    return [row for row in tools.engine.knowledge_source_batch(tenant, branch, collection="evidence", after="",
                                                               limit=10) if row.get("branch", "main") == branch]


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_a_failed_shred_never_fails_the_gate_and_leaves_the_payload_pending(tmp_path, backend, monkeypatch):
    from mnemosyne.storage import S3ObjectStoreError

    payload = RUN + b"a scan only the canary wrote " * 300
    server = _server(backend, tmp_path)
    tools, tenant = server.tools, _tenant(backend)
    objects = tools.ingestion.object_store
    try:
        _ingest(tools, tenant, RUN + b"a note on main " * 300)

        def down(*args, **kwargs):
            raise S3ObjectStoreError("s3 DELETE -> HTTP 503")

        monkeypatch.setattr(objects, "shred", down)
        result = _canary(tools, tenant, payload)

        assert not result.promoted and _branch_rows(tools, tenant, "canary-c1") == []
        assert list(objects.pending_shreds().values()) == [objects.uri_prefix + hashlib.sha256(payload).hexdigest()]
        assert _object(objects.root, payload).is_file()
    finally:
        server.close()


def test_a_failed_payload_query_still_discards_the_canary(tmp_path, monkeypatch):
    import mnemosyne.payloads as payloads

    server = _server("sqlite", tmp_path)
    tools = server.tools

    def broken(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(payloads, "_branch_only_pointers", broken)
    result = _canary(tools, "personal", RUN + b"a scan only the canary wrote " * 300)
    assert not result.promoted and _branch_rows(tools, "personal", "canary-c1") == []
    tools.branch("scratch", "operator", 0, tenant_id="personal")
    with pytest.raises(RuntimeError):  # the discard tool changes nothing and says so: the caller may retry
        tools.discard("scratch", "operator", 0, tenant_id="personal")
    server.close()


# -- registration ---------------------------------------------------------------------------------------------


def _postgres_into(tmp_path, dsn=None):
    shared = tmp_path / "data" / "objects"
    shared.mkdir(parents=True)
    tenant = f"shared-{uuid.uuid4().hex[:12]}"
    payload = RUN + b"a scan only the Postgres store holds " * 300
    server = MnemosyneMcpServer(backend="postgres", postgres_dsn=dsn or _dsn(), object_store=str(shared))
    try:
        entries = [json.loads(path.read_text()) for path in (shared / ".stores").glob("*.json")]
        _ingest(server.tools, tenant, payload)
    finally:
        server.close()
    old = time.time() - 7200
    os.utime(_object(shared, payload), (old, old))
    return shared, payload, entries


def test_a_postgres_store_records_the_database_its_connection_reached_at_open(tmp_path):
    _, _, entries = _postgres_into(tmp_path)  # recorded before any write

    (entry,) = entries
    assert {"host", "port", "dbname", "user", "search_path"} <= entry.keys()
    assert "password" not in json.dumps(entry)


def test_a_sweep_under_other_libpq_env_reaches_the_recorded_database_or_holds_back(tmp_path, monkeypatch):
    pytest.importorskip("psycopg")
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    # The Postgres store was opened with its host and port from PGHOST/PGPORT, not from its DSN.
    params = conninfo_to_dict(_dsn())
    for name, key in (("PGHOST", "host"), ("PGPORT", "port")):
        if params.get(key):
            monkeypatch.setenv(name, str(params.pop(key)))
    shared, payload, _ = _postgres_into(tmp_path, make_conninfo(**params))
    server = MnemosyneMcpServer(backend="local", store_path=str(tmp_path / "data" / "store.json"))
    tools = server.tools
    try:
        # This process's libpq defaults point elsewhere: the record names every field, so they redirect nothing.
        for name, value in {"PGHOST": str(tmp_path / "no-socket"), "PGPORT": "1", "PGDATABASE": "elsewhere"}.items():
            monkeypatch.setenv(name, value)
        report = residue_cleanup(tools.engine, apply=True, skip_compaction=True,
                                 object_store=tools.ingestion.object_store)
        assert "unreadable_object_stores" not in report and _object(shared, payload).is_file()

        # A connection that reaches another schema is not the recorded store: unreadable, nothing shredded.
        monkeypatch.setenv("PGOPTIONS", "-c search_path=pg_catalog")
        report = residue_cleanup(tools.engine, apply=True, skip_compaction=True,
                                 object_store=tools.ingestion.object_store)
        assert report["unreadable_object_stores"] and _object(shared, payload).is_file()
    finally:
        server.close()


def test_a_postgres_store_whose_connection_cannot_be_read_records_only_a_pending_marker(tmp_path):
    """A record made of the DSN alone would let libpq's environment send a later sweep to another database, so
    the store is recorded as registration pending: every sweep reads that as an unreadable store and holds back."""
    pytest.importorskip("psycopg")
    from types import SimpleNamespace

    from mnemosyne.payloads import UNREGISTERED_POSTGRES, attach_object_store
    from mnemosyne.storage import LocalObjectStore

    objects = LocalObjectStore(tmp_path / "objects")
    objects.root.mkdir()
    engine = SimpleNamespace(dsn=f"host={tmp_path / 'no-socket'} port=1 dbname=elsewhere user=reader")
    attach_object_store(engine, objects)  # logged, not raised
    assert [entry["backend"] for entry in objects.registered_stores().values()] == [UNREGISTERED_POSTGRES]


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_a_pending_payload_of_another_kind_of_object_store_waits_for_that_store(tmp_path, backend):
    server = _server(backend, tmp_path)
    tools = server.tools
    objects = tools.ingestion.object_store
    foreign = "local-object+aesgcm://sha256/" + "ab" * 32  # an encrypted store sharing the folder recorded it
    objects.record_pending_shreds([foreign])

    report = residue_cleanup(tools.engine, apply=True, skip_compaction=True, object_store=objects)
    server.close()
    assert report["after"]["pending_shreds"] == 1 and not report["ok"]
    assert list(objects.pending_shreds().values()) == [foreign]


# -- a dropped Postgres database leaves the registry ----------------------------------------------------------


def _dropped_database_record(user=None):
    """The record a Postgres store left of a database its owner has since dropped (made and dropped here)."""
    admin = os.environ.get("MNEMOSYNE_POSTGRES_ADMIN_DSN")
    if not admin:
        pytest.skip("MNEMOSYNE_POSTGRES_ADMIN_DSN is not set")
    import psycopg
    from psycopg.conninfo import make_conninfo

    from mnemosyne.payloads import postgres_connection_identity

    name = f"dropped_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    try:
        with psycopg.connect(make_conninfo(_dsn(), dbname=name)) as conn:
            entry = postgres_connection_identity(conn)
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
    return {**entry, "user": user} if user else entry


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_records_of_a_dropped_postgres_database_leave_the_registry_and_are_reported(tmp_path, backend):
    from mnemosyne.payloads import UNREGISTERED_POSTGRES, _label

    record = _dropped_database_record()
    marker = {"backend": UNREGISTERED_POSTGRES,
              "connection": {"PGHOST": record["host"], "port": record["port"], "dbname": record["dbname"],
                             "user": record["user"]}}  # its DSN's fields over its libpq environment's
    labels = sorted(_label(entry) for entry in (record, marker))
    server = _server(backend, tmp_path)
    tools = server.tools
    objects = tools.ingestion.object_store
    try:
        payloads = [RUN + f"a scan of run {n} ".encode() * 300 for n in range(3)]
        cid = _ingest(tools, "personal", payloads[0])
        for entry in (record, marker):
            objects.register_store(entry)
        result = tools.forget("personal", cid)
        assert sorted(result["pruned_store_records"]) == labels and "pending_shred" not in result
        assert not _object(objects.root, payloads[0]).exists()
        assert [e["backend"] for e in objects.registered_stores().values()] == [backend]

        tools.branch("scratch", "operator", 0, tenant_id="personal")
        _ingest(tools, "personal", payloads[1], branch="scratch")
        for entry in (record, marker):
            objects.register_store(entry)
        shred = tools.discard("scratch", "operator", 0, tenant_id="personal")["object_shred"]
        assert sorted(shred["pruned_store_records"]) == labels and shred["shredded"] == 1

        tools.engine.forget(tenant_id="personal", cid=_ingest(tools, "personal", payloads[2]), branch="main")
        for entry in (record, marker):
            objects.register_store(entry)
        report = residue_cleanup(tools.engine, apply=True, skip_compaction=True, object_store=objects)
        assert report["pruned_store_records"] == labels and "unreadable_object_stores" not in report
        assert not _object(objects.root, payloads[2]).exists()
    finally:
        server.close()


@pytest.mark.parametrize("record", ["unknown_role", "unreachable", "service"])
def test_a_postgres_record_the_server_cannot_vouch_is_gone_holds_the_sweep_back(tmp_path, record):
    entry = _dropped_database_record(user="no_such_role_here" if record == "unknown_role" else None)
    if record == "unreachable":
        entry = {**entry, "host": str(tmp_path / "no-socket"), "port": "1"}
    elif record == "service":
        entry = {**entry, "service": "no-such-service"}
    payload = RUN + b"a scan a dropped database might have named " * 300
    server = _server("local", tmp_path)
    tools = server.tools
    objects = tools.ingestion.object_store
    try:
        cid = _ingest(tools, "personal", payload)
        objects.register_store(entry)
        result = tools.forget("personal", cid)
        assert "pruned_store_records" not in result and result["pending_shred"]["count"] == 1
        assert _object(objects.root, payload).is_file() and entry in objects.registered_stores().values()
    finally:
        server.close()


def test_a_machine_local_postgres_record_in_a_bucket_is_never_judged_from_this_machine():
    from mnemosyne.payloads import _postgres_database_dropped

    for host in ("/tmp", "localhost", "127.0.0.1", "::1", "@abstract"):
        # Another machine's socket or localhost: this machine's server says nothing about it. Not even asked.
        assert not _postgres_database_dropped({"host": host, "port": "5432", "dbname": "gone"}, bucket=True)


def test_a_dropped_database_is_judged_only_when_its_own_connection_is_refused_for_that_name():
    from mnemosyne.payloads import _postgres_database_dropped

    record = _dropped_database_record()
    assert _postgres_database_dropped(record, bucket=False)  # its server refuses it as gone, pg_database agrees
    # A pooler at the recorded host and port (PgBouncer) may alias the name or route the maintenance database to
    # another server whose pg_database never knew it: only the recorded connection's own refusal counts.
    for refusal in ("FATAL:  no such database: " + record["dbname"], "FATAL:  pgbouncer cannot connect to server",
                    'FATAL:  database "another" does not exist'):
        assert not _postgres_database_dropped(record, bucket=False, refusal=refusal)
