"""Discarding a branch shreds the payloads only its rows used, here and in backups; residue finds older leftovers.

Also: backups written with --to are registered, so forget reaches them, and an unreachable one is reported.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import uuid
from pathlib import Path

import pytest

from mnemosyne.backup import _export, backup_store, list_backups, verify_backup
from mnemosyne.mcp_server import MnemosyneMcpServer
from mnemosyne.residue import residue_cleanup

USER = "owner"
TENANT = "personal"


def _store(tmp_path, backend):
    return tmp_path / "data" / ("memory" if backend == "sqlite" else "store.json")


def _server(backend, tmp_path):
    if backend == "postgres":
        dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN")
        if not dsn:
            pytest.skip("MNEMOSYNE_POSTGRES_DSN is not set")
        pytest.importorskip("psycopg")
        return MnemosyneMcpServer(backend="postgres", postgres_dsn=dsn, object_store=str(tmp_path / "objects"))
    return MnemosyneMcpServer(backend=backend, store_path=str(_store(tmp_path, backend)))


def _ingest(tools, tenant, payload, branch="main"):
    return tools.ingest(tenant, USER, "user", "file", data=payload, media_type="application/octet-stream",
                        modality="file", branch=branch)["cid"]


def _object(tools, payload):
    return Path(tools.ingestion.object_store.root) / (cid := hashlib.sha256(payload).hexdigest())[:2] / cid


def _backup_copies(backup, payload):
    cid = hashlib.sha256(payload).hexdigest()
    return [p for p in Path(backup).rglob("*") if p.is_file() and (
        p.name == cid or (p.name == ".keys.json" and cid in p.read_text()))]


@pytest.mark.parametrize("backend", ["local", "sqlite", "postgres"])
def test_discard_shreds_payloads_only_the_branch_used(tmp_path, backend):
    server = _server(backend, tmp_path)
    tenant = TENANT if backend != "postgres" else f"discard-{uuid.uuid4().hex[:12]}"
    tools = server.tools
    try:
        shared, own = b"a scan kept on main " * 300, b"a draft only the branch held " * 300
        _ingest(tools, tenant, shared)
        tools.branch("scratch", "operator", 0, tenant_id=tenant)
        _ingest(tools, tenant, shared, branch="scratch")
        _ingest(tools, tenant, own, branch="scratch")
        assert _object(tools, own).is_file() and _object(tools, shared).is_file()

        result = tools.discard("scratch", "operator", 0, tenant_id=tenant)

        assert result["object_shred"]["shredded"] == 1
        assert not _object(tools, own).exists()
        assert tools.ingestion.object_store.read_bytes(
            tools.ingestion.object_store.uri_prefix + hashlib.sha256(shared).hexdigest()) == shared
    finally:
        server.close()


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_discard_removes_the_branch_payload_from_backups(tmp_path, backend):
    server = _server(backend, tmp_path)
    tools = server.tools
    own, shared = b"a scan only the branch held " * 300, b"a scan main still uses " * 300
    _ingest(tools, TENANT, shared)
    tools.branch("scratch", "operator", 0, tenant_id=TENANT)
    _ingest(tools, TENANT, own, branch="scratch")
    store = _store(tmp_path, backend)
    beside = backup_store(backend, store)["backup"]
    offsite = backup_store(backend, store, tmp_path / "offsite")["backup"]
    assert all(_backup_copies(b, own) and _backup_copies(b, shared) for b in (beside, offsite))

    result = tools.discard("scratch", "operator", 0, tenant_id=TENANT)
    server.close()

    assert result["object_shred"]["shredded"] == 1 and result["object_shred"]["backup_copies_removed"] == 2
    for backup in (beside, offsite):
        verify_backup(backup)
        assert _backup_copies(backup, own) == [] and _backup_copies(backup, shared)


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_tenant_discard_removes_only_its_backup_payloads_when_another_tenant_keeps_the_branch(tmp_path, backend):
    server = _server(backend, tmp_path)
    tools = server.tools
    mine, theirs = b"a scan this tenant discards " * 300, b"a scan the other tenant keeps " * 300
    for tenant, payload in ((TENANT, mine), ("work", theirs)):
        _ingest(tools, tenant, b"a note on main of " + tenant.encode())
        tools.branch("scratch", "operator", 0, tenant_id=tenant)
        _ingest(tools, tenant, payload, branch="scratch")
    backup = backup_store(backend, _store(tmp_path, backend))["backup"]

    result = tools.discard("scratch", "operator", 0, tenant_id=TENANT)
    server.close()

    assert result["object_shred"]["backup_copies_removed"] == 1
    assert _backup_copies(backup, mine) == [] and _backup_copies(backup, theirs)
    verify_backup(backup)


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_residue_finds_payloads_older_discards_left(tmp_path, backend):
    server = _server(backend, tmp_path)
    tools = server.tools
    own, young = b"an old discard left this scan " * 300, b"a scan still being written " * 300
    tools.branch("scratch", "operator", 0, tenant_id=TENANT)
    _ingest(tools, TENANT, own, branch="scratch")
    store = _store(tmp_path, backend)
    backup = backup_store(backend, store)["backup"]
    tools.engine.discard("scratch", tenant_id=TENANT)  # below the facade, as older versions discarded
    old = time.time() - 7200
    os.utime(_object(tools, own), (old, old))
    tools.ingestion.object_store.put_bytes(young, TENANT)  # unnamed, but too young to judge

    objects = tools.ingestion.object_store
    dry = residue_cleanup(tools.engine, object_store=objects)
    assert dry["counts"]["orphaned_objects"] == 1 and dry["counts"]["backup_orphaned_objects"] == 1
    assert _object(tools, own).is_file() and _backup_copies(backup, own)
    report = residue_cleanup(tools.engine, apply=True, skip_compaction=True, object_store=objects)
    server.close()

    assert report["after"]["orphaned_objects"] == 0 and report["after"]["backup_orphaned_objects"] == 0
    assert not _object(tools, own).exists() and _object(tools, young).is_file()
    assert _backup_copies(backup, own) == []
    verify_backup(backup)


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_residue_keeps_payloads_a_neighbouring_store_names(tmp_path, backend):
    # A JSON store and a SQLite root side by side share <dir>/objects: neither's sweep may shred the other's payload.
    other = "sqlite" if backend == "local" else "local"
    neighbour = MnemosyneMcpServer(backend=other, store_path=str(_store(tmp_path, other)))
    payload = b"a scan only the neighbouring store holds " * 300
    _ingest(neighbour.tools, TENANT, payload)
    neighbour.close()
    server = _server(backend, tmp_path)
    tools = server.tools
    old = time.time() - 7200
    os.utime(_object(tools, payload), (old, old))

    report = residue_cleanup(tools.engine, apply=True, skip_compaction=True, object_store=tools.ingestion.object_store)
    server.close()

    assert report["counts"]["orphaned_objects"] == 0 and _object(tools, payload).is_file()


def test_residue_keeps_a_backup_payload_a_main_row_still_names(tmp_path):
    server = _server("sqlite", tmp_path)
    tools = server.tools
    payload = b"a scan the current store lost " * 300
    cid = _ingest(tools, TENANT, payload)
    backup = backup_store("sqlite", _store(tmp_path, "sqlite"))["backup"]
    # The current store lost the row (not an erasure): the backup's copy is the only one left.
    with tools.engine._lock:
        conn = tools.engine._connect(TENANT)
        with conn:
            conn.execute("DELETE FROM evidence WHERE cid = ?", (cid,))
    report = residue_cleanup(tools.engine, apply=True, skip_compaction=True,
                             object_store=tools.ingestion.object_store)
    server.close()

    assert report["counts"]["backup_orphaned_objects"] == 0 and _backup_copies(backup, payload)


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_forget_scrubs_registered_backups_and_reports_unreachable_ones(tmp_path, backend):
    server = _server(backend, tmp_path)
    tools = server.tools
    store = _store(tmp_path, backend)
    secret = tools.capture(TENANT, USER, "user", "chat", "My locker code is 5530.")["cid"]
    payload = b"a private scan " * 300
    blob = _ingest(tools, TENANT, payload)
    offsite = backup_store(backend, store, tmp_path / "offsite" / "copy")["backup"]
    drive = backup_store(backend, store, tmp_path / "drive" / "copy")["backup"]
    gone = backup_store(backend, store, tmp_path / "deleted" / "copy")["backup"]
    assert sorted(map(str, list_backups(backend, store))) == sorted([offsite, drive, gone])
    shutil.rmtree(gone)  # deleted by its owner: forgotten by the registry
    (tmp_path / "drive").rename(tmp_path / "unplugged")  # a drive not mounted now

    result = tools.forget(TENANT, secret)
    assert result["backups"] == {"scrubbed": 1, "failed": 0, "unreachable": [drive]}
    assert tools.forget(TENANT, blob)["backups"]["scrubbed"] == 1
    verify_backup(offsite)
    assert secret not in {row["cid"] for row in _export(backend, Path(offsite, store.name))["evidence"]
                          if not row.get("erased")}
    assert _backup_copies(offsite, payload) == []
    report = residue_cleanup(tools.engine, object_store=tools.ingestion.object_store)
    server.close()
    assert report["unreachable_backups"] == [drive]
    assert list_backups(backend, store) == [Path(offsite)]


def test_signed_deletion_goes_through_the_forget_facade_and_reaches_backups(tmp_path):
    from mnemosyne.deletion import SCHEMA, DeletionCoordinator
    from mnemosyne.security import SecurityPolicy, SessionIdentity, TrustTier

    server = _server("sqlite", tmp_path)
    tools = server.tools
    payload = b"a scan a legal request removes " * 300
    blob = _ingest(tools, TENANT, payload)
    backup = backup_store("sqlite", _store(tmp_path, "sqlite"))["backup"]
    identity = SessionIdentity(tenant_id=TENANT, user_id=USER, role="operator",
                               source_trust_tier=int(TrustTier.DIRECT_USER), session_id="legal-session")
    coordinator = DeletionCoordinator(engine=tools.engine, session_identity=identity, security_policy=SecurityPolicy())
    assert coordinator.tools is tools

    manifest = coordinator.delete(schema=SCHEMA, operation_id=str(uuid.uuid4()), tenant_id=TENANT, user_id=USER,
                                  source_refs=[blob], branch_scope="main", mode="hard_delete_legal",
                                  requested_by_role="legal", reason="legal request")
    server.close()

    assert manifest["summary"]["complete"]
    assert not _object(tools, payload).exists() and _backup_copies(backup, payload) == []
    verify_backup(backup)


def test_a_backup_missing_from_an_unmounted_drive_stays_registered_as_unreachable(tmp_path):
    server = _server("sqlite", tmp_path)
    secret = server.tools.capture(TENANT, USER, "user", "chat", "My locker code is 4417.")["cid"]
    store = _store(tmp_path, "sqlite")
    usb = backup_store("sqlite", store, tmp_path / "mnt" / "usb" / "copy")["backup"]
    registry = store.parent / "backups" / "registry.json"
    entries = json.loads(registry.read_text())
    # The drive was unmounted: its empty mount point is left, on another device than the backup was written to.
    entries[0]["device"] += 1
    registry.write_text(json.dumps(entries))
    shutil.rmtree(usb)

    assert server.tools.forget(TENANT, secret)["backups"]["unreachable"] == [usb]
    server.close()
    assert [entry["path"] for entry in json.loads(registry.read_text())] == [usb]
