"""A bucket shared with stores its registry may not know, a Postgres store that cannot be identified, and harmless
search_path drift: erasure never shreds bytes another store might still name, and never loses the user's write.
"""

from __future__ import annotations

import hashlib
import os
import time
import uuid

import pytest

from mnemosyne.engine import LocalMemoryEngine
from mnemosyne.ingestion import IngestionPipeline
from mnemosyne.mcp_tools import MemoryTools
from mnemosyne.residue import residue_cleanup
from mnemosyne.storage import LocalObjectStore, S3ObjectStore
from tests.test_storage_s3_media import _FakeS3

RUN = uuid.uuid4().hex.encode()


def _tools(tmp_path, bucket, name="a", engine_class=LocalMemoryEngine):
    engine = engine_class(store_path=tmp_path / name / "store.json")
    return MemoryTools(engine, ingestion=IngestionPipeline(engine, object_store=bucket))


def _ingest(tools, payload, branch="main"):
    return tools.ingest("t1", "u", "user", "file", data=payload, media_type="application/octet-stream",
                        modality="file", branch=branch)["cid"]


def _uri(bucket, payload):
    return bucket.uri_prefix + hashlib.sha256(payload).hexdigest()


def test_an_unconfirmed_bucket_shreds_only_bytes_this_store_alone_wrote_until_its_owner_confirms(tmp_path):
    bucket = S3ObjectStore(_FakeS3())
    own, older, both = (RUN + text * 300 for text in (b"a scan only this store wrote ", b"a scan an older store wrote ",
                                                       b"a scan two stores wrote "))
    bucket.put_bytes(older, tenant_id="t1")  # an older store sharing the bucket wrote it, before writers were kept
    tools, other = _tools(tmp_path, bucket), _tools(tmp_path, bucket, "b")
    own_cid, older_cid, both_cid = _ingest(tools, own), _ingest(tools, older), _ingest(tools, both)
    other.forget("t1", _ingest(other, both))  # wrote the same bytes, then forgot them: they are still not ours alone

    result = tools.forget("t1", own_cid)
    assert not bucket.exists(_uri(bucket, own)) and "pending_unconfirmed_bucket" not in result
    assert bucket.object_writers(hashlib.sha256(own).hexdigest()) == {}  # a shred forgets its writers

    for cid, payload in ((older_cid, older), (both_cid, both)):
        result = tools.forget("t1", cid)
        assert result["erased"] and tools.engine.get_evidence("t1", cid, "main") is None  # erased now
        assert result["branch_results"]["main"]["object_shred"]["reason"] == "pending_unconfirmed_bucket"
        assert result["pending_unconfirmed_bucket"]["count"] == 1 and bucket.exists(_uri(bucket, payload))
    assert sorted(bucket.pending_shreds().values()) == sorted(_uri(bucket, p) for p in (older, both))

    report = residue_cleanup(tools.engine, apply=True, skip_compaction=True, object_store=bucket)
    assert report["pending_unconfirmed_bucket"]["count"] == 2 and not report["ok"]
    assert report["after"]["pending_shreds"] == 2 and bucket.exists(_uri(bucket, older))

    report = residue_cleanup(tools.engine, apply=True, skip_compaction=True, object_store=bucket,
                             every_bucket_store_registered=True)
    acknowledged = bucket.registry_acknowledgement()
    assert report["bucket_registry_acknowledged"] == acknowledged and acknowledged["acknowledged_at"]
    assert {"user", "store"} <= acknowledged["acknowledged_by"].keys()
    assert sorted(set(acknowledged["registered_stores"])) == sorted(str((tmp_path / n / "store.json").resolve()) for n in "ab")
    assert report["ok"] and report["after"]["pending_shreds"] == 0 and "pending_unconfirmed_bucket" not in report
    assert not bucket.exists(_uri(bucket, older)) and not bucket.exists(_uri(bucket, both))

    # The acknowledgement is durable: a later forget, from a fresh process's view of the bucket, shreds at once.
    later = RUN + b"a scan an older store wrote, after the owner confirmed " * 300
    bucket.put_bytes(later, tenant_id="t1")
    fresh = _tools(tmp_path, S3ObjectStore(bucket._s3), "c")
    result = fresh.forget("t1", _ingest(fresh, later))
    assert "pending_unconfirmed_bucket" not in result and not bucket.exists(_uri(bucket, later))


def test_residue_holds_erased_bucket_payloads_another_store_may_name_and_shreds_this_stores_own(tmp_path):
    bucket = S3ObjectStore(_FakeS3())
    own, older = RUN + b"a scan an old forget left, ours " * 300, RUN + b"a scan an old forget left, shared " * 300
    bucket.put_bytes(older, tenant_id="t1")
    tools = _tools(tmp_path, bucket)
    for cid in (_ingest(tools, own), _ingest(tools, older)):
        tools.engine.forget(tenant_id="t1", cid=cid, branch="main")  # below the facade: the bytes stay

    preview = residue_cleanup(tools.engine, object_store=bucket)
    assert preview["counts"]["erased_objects"] == 2 and preview["pending_unconfirmed_bucket"]["count"] == 1
    assert bucket.pending_shreds() == {}  # a dry run changes nothing

    report = residue_cleanup(tools.engine, apply=True, skip_compaction=True, object_store=bucket)
    assert not bucket.exists(_uri(bucket, own)) and bucket.exists(_uri(bucket, older))
    assert list(bucket.pending_shreds().values()) == [_uri(bucket, older)]
    assert report["pending_unconfirmed_bucket"]["count"] == 1 and not report["ok"]


def test_a_discard_on_an_unconfirmed_bucket_holds_bytes_it_did_not_alone_write(tmp_path):
    bucket = S3ObjectStore(_FakeS3())
    own, older = RUN + b"a scan only the branch wrote " * 300, RUN + b"a scan an older store wrote too " * 300
    bucket.put_bytes(older, tenant_id="t1")
    tools = _tools(tmp_path, bucket)
    tools.branch("scratch", "operator", 0, tenant_id="t1")
    _ingest(tools, own, branch="scratch")
    _ingest(tools, older, branch="scratch")

    report = tools.discard("scratch", "operator", 0, tenant_id="t1")["object_shred"]
    assert report["shredded"] == 1 and report["pending_unconfirmed_bucket"]["count"] == 1
    assert not bucket.exists(_uri(bucket, own)) and bucket.exists(_uri(bucket, older))
    assert list(bucket.pending_shreds().values()) == [_uri(bucket, older)]


def test_a_local_folder_needs_no_acknowledgement_and_records_no_writers(tmp_path):
    objects = LocalObjectStore(tmp_path / "objects")
    tools = _tools(tmp_path, objects)
    payload = RUN + b"a scan in a folder " * 300
    result = tools.forget("t1", _ingest(tools, payload))
    assert "pending_unconfirmed_bucket" not in result and not objects.exists(_uri(objects, payload))
    assert not (objects.root / ".writers").exists()
    report = residue_cleanup(tools.engine, apply=True, skip_compaction=True, object_store=objects,
                             every_bucket_store_registered=True)
    assert "bucket_registry_acknowledged" not in report and objects.registry_acknowledgement() is None


# -- a Postgres store whose connection cannot be identified ---------------------------------------------------


class _UnidentifiedPostgres(LocalMemoryEngine):
    """Writes like any store, but its identity connection fails (a DSN libpq cannot reach for a second session)."""

    dsn = ("host=/nonexistent-mnemosyne-socket port=1 dbname=elsewhere user=reader password=never-recorded "
           "sslpassword=never-recorded-either")


def test_an_unidentified_postgres_store_still_writes_and_every_sweep_holds_back_until_it_registers(
        tmp_path, monkeypatch):
    pytest.importorskip("psycopg")
    import mnemosyne.payloads as payloads

    objects = LocalObjectStore(tmp_path / "data" / "objects")
    objects.root.mkdir(parents=True)
    pg = _tools(tmp_path, objects, "pg", _UnidentifiedPostgres)
    payload = RUN + b"a scan the unidentified store holds " * 300
    pg_cid = _ingest(pg, payload)  # the user's write is never lost
    assert pg.engine.get_evidence("t1", pg_cid, "main") is not None and objects.exists(_uri(objects, payload))
    (marker,) = objects.registered_stores().values()
    assert marker["backend"] == payloads.UNREGISTERED_POSTGRES and "never-recorded" not in str(marker)

    # Another store sharing the folder holds the same bytes, forgets them, and sweeps: it reads the marker as an
    # unreadable store, so nothing is shredded and its forget waits on the pending-shred list.
    other = _tools(tmp_path, objects, "other")
    result = other.forget("t1", _ingest(other, payload))
    assert result["pending_shred"]["unreadable_object_stores"][0].startswith("postgres store not yet registered")
    report = residue_cleanup(other.engine, apply=True, skip_compaction=True, object_store=objects)
    assert report["unreadable_object_stores"] and objects.exists(_uri(objects, payload)) and not report["ok"]

    # Once its identity resolves, its next write registers it and clears the marker.
    identity = {"backend": "postgres", "host": "/sock", "port": "5432", "dbname": "mnemo", "user": "reader",
                "search_path": "public", "schema": "public"}
    monkeypatch.setattr(payloads, "_engine_postgres_identity", lambda dsn: dict(identity))
    _ingest(pg, RUN + b"a later scan " * 300)
    entries = list(objects.registered_stores().values())
    assert identity in entries and sorted(entry["backend"] for entry in entries) == ["local", "postgres"]


def test_a_sweep_by_the_identified_store_itself_replaces_its_own_pending_marker(tmp_path, monkeypatch):
    """A process that wrote the marker and never wrote again must not hold every sweep back for good."""
    pytest.importorskip("psycopg")
    import mnemosyne.payloads as payloads

    objects = LocalObjectStore(tmp_path / "data" / "objects")
    objects.root.mkdir(parents=True)
    pg = _tools(tmp_path, objects, "pg", _UnidentifiedPostgres)
    assert [e["backend"] for e in objects.registered_stores().values()] == [payloads.UNREGISTERED_POSTGRES]
    identity = {"backend": "postgres", "host": "/sock", "port": "5432", "dbname": "mnemo", "user": "reader",
                "search_path": "public", "schema": "public"}
    monkeypatch.setattr(payloads, "_engine_postgres_identity", lambda dsn: dict(identity))
    _, unreadable = payloads.other_store_references(pg.engine, objects)
    assert unreadable == [] and list(objects.registered_stores().values()) == [identity]


def test_the_same_store_writing_its_own_bytes_again_keeps_them_its_own(tmp_path):
    bucket = S3ObjectStore(_FakeS3())
    tools = _tools(tmp_path, bucket)
    payload = RUN + b"a scan ingested twice by one store " * 300
    first = _ingest(tools, payload)
    tools.branch("scratch", "operator", 0, tenant_id="t1")
    _ingest(tools, payload, branch="scratch")
    assert list(bucket.object_writers(hashlib.sha256(payload).hexdigest()).values()) == [True]
    tools.discard("scratch", "operator", 0, tenant_id="t1")
    result = tools.forget("t1", first)
    assert "pending_unconfirmed_bucket" not in result and not bucket.exists(_uri(bucket, payload))


# -- search_path drift ----------------------------------------------------------------------------------------


def _dsn():
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
    if not dsn:
        pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
    pytest.importorskip("psycopg")
    return dsn


def test_harmless_search_path_drift_keeps_a_postgres_store_readable_and_another_schema_does_not(
        tmp_path, monkeypatch):
    from mnemosyne.mcp_server import MnemosyneMcpServer
    from mnemosyne.payloads import _registered_postgres_pointers

    shared = tmp_path / "data" / "objects"
    shared.mkdir(parents=True)
    payload = RUN + b"a scan only the Postgres store holds " * 300
    server = MnemosyneMcpServer(backend="postgres", postgres_dsn=_dsn(), object_store=str(shared))
    try:
        server.tools.ingest(f"drift-{uuid.uuid4().hex[:12]}", "u", "user", "file", data=payload,
                            media_type="application/octet-stream", modality="file")
    finally:
        server.close()
    old = time.time() - 7200
    cid = hashlib.sha256(payload).hexdigest()
    os.utime(shared / cid[:2] / cid, (old, old))
    (entry,) = [e for e in LocalObjectStore(shared).registered_stores().values() if e["schema"]]
    assert entry["schema"] == "public"

    # The search path string drifts (a schema without Mnemosyne tables joins it): the same store, still read.
    monkeypatch.setenv("PGOPTIONS", "-c search_path=information_schema,public")
    assert LocalObjectStore(shared).uri_prefix + cid in _registered_postgres_pointers(entry, None)
    older = {k: v for k, v in entry.items() if k != "schema"} | {"search_path": "nonexistent_schema,public"}
    assert LocalObjectStore(shared).uri_prefix + cid in _registered_postgres_pointers(older, None)

    local = MnemosyneMcpServer(backend="local", store_path=str(tmp_path / "data" / "store.json"))
    try:
        report = residue_cleanup(local.tools.engine, apply=True, skip_compaction=True,
                                 object_store=local.tools.ingestion.object_store)
        assert "unreadable_object_stores" not in report and (shared / cid[:2] / cid).is_file()

        # A path that resolves the tables elsewhere (here: nowhere) is another store: unreadable, nothing shredded.
        monkeypatch.setenv("PGOPTIONS", "-c search_path=pg_catalog")
        with pytest.raises(ValueError):
            _registered_postgres_pointers(entry, None)
    finally:
        local.close()


def test_a_bucket_records_the_pending_marker_again_whenever_identification_fails_again(tmp_path, monkeypatch):
    pytest.importorskip("psycopg")
    import mnemosyne.payloads as payloads

    bucket = S3ObjectStore(_FakeS3())
    pg = _tools(tmp_path, bucket, "pg", _UnidentifiedPostgres)
    backends = lambda: sorted(entry["backend"] for entry in bucket.registered_stores().values())  # noqa: E731
    assert backends() == [payloads.UNREGISTERED_POSTGRES]

    real = payloads._engine_postgres_identity
    monkeypatch.setattr(payloads, "_engine_postgres_identity", lambda dsn: {
        "backend": "postgres", "host": "/sock", "port": "5432", "dbname": "mnemo", "user": "reader",
        "search_path": "public", "schema": "public"})
    _ingest(pg, RUN + b"a scan written once identified " * 300)
    assert backends() == ["postgres"]

    monkeypatch.setattr(payloads, "_engine_postgres_identity", real)  # its identity connection fails again
    _ingest(pg, RUN + b"a scan written while unidentified " * 300)
    assert backends() == ["postgres", payloads.UNREGISTERED_POSTGRES]
