"""Backups copy the whole store; restore and forget keep erasures in every copy."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import stat
import threading
from pathlib import Path

import pytest

from tests.records import export_store
from mnemosyne.backup import backup_store, restore_store, verify_backup
from mnemosyne.mcp_server import MnemosyneMcpServer

TENANT, USER = "personal", "owner"


def _server(backend, store):
    return MnemosyneMcpServer(backend=backend, store_path=str(store))


def _capture(tools, text):
    return tools.capture(TENANT, USER, "user", "chat", text)["cid"]


def _contents(backend, store):
    return {row["cid"]: row["content"] for row in export_store(backend, store)["evidence"]
            if row["tenant_id"] == TENANT and not row.get("erased")}


def _store(tmp_path, backend):
    return tmp_path / "data" / ("memory" if backend == "sqlite" else "store.json")


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_explicit_default_skills_path_is_backed_up_and_restored_in_isolation(tmp_path, monkeypatch, backend):
    from mnemosyne.backup import _tools
    from mnemosyne.experience.integration import learning_skill_store

    store = _store(tmp_path, backend)
    skills = (store if backend == "sqlite" else store.parent) / "skills.sqlite"
    monkeypatch.setenv("MNEMOSYNE_SKILLS_DB", str(skills))
    server = _server(backend, store)
    kept = _capture(server.tools, "Remember the default library.")
    assert learning_skill_store(server.engine, create=True).path == skills
    server.close()
    copy = tmp_path / "copy"
    backup_store(backend, store, copy)
    copied = copy / skills.relative_to(store.parent)
    assert copied.is_file()
    staging = Path(shutil.copytree(copy, tmp_path / "staged"))
    staged = _tools(backend, staging / store.name, staging / "objects")
    try:
        assert learning_skill_store(staged.engine).path == staging / skills.relative_to(store.parent)
    finally:
        staged.close()
    restore_store(backend, store, copy)
    assert kept in _contents(backend, store)
    monkeypatch.setenv("MNEMOSYNE_SKILLS_DB", str(tmp_path / "other" / "skills.sqlite"))
    with pytest.raises(ValueError, match="MNEMOSYNE_SKILLS_DB"):
        backup_store(backend, store, tmp_path / "refused")


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_restore_rolls_back_file_swap_if_previous_store_cannot_be_sealed(tmp_path, monkeypatch, backend):
    store = _store(tmp_path, backend)
    server = _server(backend, store)
    first = _capture(server.tools, "First version")
    server.close()
    saved = Path(backup_store(backend, store)["backup"])
    server = _server(backend, store)
    later = _capture(server.tools, "Added after backup")
    server.close()

    def fail(*args):
        raise OSError("manifest write failed")

    monkeypatch.setattr("mnemosyne.backup._write_manifest", fail)
    with pytest.raises(OSError, match="manifest write failed"):
        restore_store(backend, store, saved)
    assert set(_contents(backend, store)) == {first, later}
    assert verify_backup(saved)["backend"] == backend
    assert not list((store.parent / "backups").glob("pre-restore-*"))


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_restore_round_trips_and_reapplies_erasures_made_after_the_backup(tmp_path, backend, monkeypatch):
    store = _store(tmp_path, backend)
    server = _server(backend, store)
    kept = _capture(server.tools, "My favourite colour is teal.")
    tombstoned = _capture(server.tools, "My sister lives in Lyon.")
    hard = _capture(server.tools, "My bank PIN hint is the old street name.")
    blob = server.tools.ingest(TENANT, USER, "user", "file", data=b"private scan " * 400,
                               media_type="application/octet-stream", modality="file")["cid"]
    server.close()
    before = _contents(backend, store)
    outside = tmp_path / "offsite"
    made = backup_store(backend, store, outside)
    assert stat.S_IMODE(outside.stat().st_mode) == 0o700
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in outside.rglob("*") if p.is_file())
    assert verify_backup(outside)["files"] and made["files"] == len(verify_backup(outside)["files"])
    # A copy made by hand is registered nowhere, so forget cannot scrub it: restore alone must keep the erasures.
    outside = Path(shutil.copytree(outside, tmp_path / "copied"))

    server = _server(backend, store)
    assert server.tools.forget(TENANT, tombstoned)["erased"]
    assert server.tools.forget(TENANT, hard, requested_by="legal", erasure_mode="hard_delete_legal")["erased"]
    assert server.tools.forget(TENANT, blob)["erased"]
    later = _capture(server.tools, "I bought a green bicycle.")
    server.close()
    objects = sorted(p.name for p in (store.parent / "objects").rglob("*") if p.is_file())

    with monkeypatch.context() as context:
        if backend == "sqlite":
            from mnemosyne.sqlite_engine import SqliteEngine

            context.setattr(SqliteEngine, "export_all", lambda self: pytest.fail("read all audit and vector data"))
        report = restore_store(backend, store, outside)

    assert report["erasures"]["tombstoned"] == 2 and report["erasures"]["hard_deleted"] == 1
    restored = _contents(backend, store)
    assert restored == {cid: text for cid, text in before.items() if cid in {kept}}
    assert later not in restored
    # Shredded payloads stay shredded: the current object store is kept as it is.
    assert sorted(p.name for p in (store.parent / "objects").rglob("*") if p.is_file()) == objects
    # The replaced store became a verified backup of its own, never deleted.
    assert verify_backup(report["previous"])["backend"] == backend
    assert later in _contents(backend, Path(report["previous"]) / store.name)


def test_forget_scrubs_every_backup_of_the_store(tmp_path):
    store = _store(tmp_path, "sqlite")
    server = _server("sqlite", store)
    secret = _capture(server.tools, "My locker code is 4417.")
    other = _capture(server.tools, "I like long walks.")
    # Another client keeps writing while the backup runs; the online copy is still consistent.
    writer = _server("sqlite", store)
    thread = threading.Thread(target=lambda: [_capture(writer.tools, f"Note {n} from a busy client.")
                                              for n in range(40)])
    thread.start()
    backup = backup_store("sqlite", store)["backup"]
    thread.join()
    writer.close()
    result = server.tools.forget(TENANT, secret)
    server.close()

    assert result["backups"] == {"scrubbed": 1, "failed": 0}
    copy = _contents("sqlite", Path(backup, "memory"))
    assert secret not in copy and other in copy
    verify_backup(backup)  # resealed: hashes match the scrubbed files
    for db in (store.parent / "backups").rglob(f"{TENANT}.db"):
        assert not sqlite3.connect(db).execute(
            "SELECT 1 FROM evidence WHERE content LIKE '%4417%'").fetchone()


def test_restore_refuses_a_store_in_use_and_a_tampered_backup(tmp_path):
    store = _store(tmp_path, "sqlite")
    server = _server("sqlite", store)
    _capture(server.tools, "My favourite tea is sencha.")
    backup = backup_store("sqlite", store)["backup"]
    with pytest.raises(ValueError, match="in use"):
        restore_store("sqlite", store, backup)
    server.close()
    assert [p for p in (store.parent / "backups").iterdir() if p.is_dir()] == [Path(backup)]

    tampered = next(name for name in json.loads(Path(backup, "manifest.json").read_text())["files"]
                    if name.endswith(".db"))
    with open(Path(backup, tampered), "r+b") as handle:
        handle.seek(200)
        handle.write(b"\xff")
    with pytest.raises(ValueError, match="does not match"):
        restore_store("sqlite", store, backup)


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_forget_on_a_branch_newer_than_the_backup_keeps_the_backup_sealed(tmp_path, backend):
    store = _store(tmp_path, backend)
    server = _server(backend, store)
    _capture(server.tools, "An old note.")
    backup = backup_store(backend, store)["backup"]
    server.tools.branch("scratch", "operator", 0, tenant_id=TENANT)
    cid = server.tools.capture(TENANT, USER, "user", "chat", "A branch note.", branch="scratch")["cid"]
    result = server.tools.forget(TENANT, cid, branch="scratch")
    server.close()

    assert result["erased"] and result["backups"] == {"scrubbed": 1, "failed": 0}
    verify_backup(backup)


def test_a_forget_during_a_backup_still_reaches_that_backup(tmp_path, monkeypatch):
    import mnemosyne.backup as backup_module

    store = _store(tmp_path, "sqlite")
    server = _server("sqlite", store)
    secret = _capture(server.tools, "My locker code is 9921.")
    copied, go = threading.Event(), threading.Event()
    original = backup_module.sqlite_online_backup

    def slow_copy(*args, **kwargs):
        original(*args, **kwargs)  # the copy still holds the secret
        copied.set()
        go.wait(10)

    monkeypatch.setattr(backup_module, "sqlite_online_backup", slow_copy)
    made = {}
    backup_thread = threading.Thread(target=lambda: made.update(backup_store("sqlite", store)))
    backup_thread.start()
    assert copied.wait(10)
    result = {}
    forget_thread = threading.Thread(target=lambda: result.update(server.tools.forget(TENANT, secret)))
    forget_thread.start()
    forget_thread.join(1)
    go.set()
    backup_thread.join()
    forget_thread.join()
    server.close()

    assert result["erased"] and result["backups"] == {"scrubbed": 1, "failed": 0}
    assert secret not in _contents("sqlite", Path(made["backup"], "memory"))
    verify_backup(made["backup"])


@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_forget_scrubs_only_backups_holding_it_and_no_restore_brings_it_back(tmp_path, monkeypatch, backend):
    import mnemosyne.backup as backup_module

    store = _store(tmp_path, backend)
    server = _server(backend, store)
    secret = _capture(server.tools, "My safe combination is 31-07-44.")
    kept = _capture(server.tools, "I keep bees on the roof.")
    server.close()
    oldest = backup_store(backend, store)["backup"]
    # A hand-made copy is never scrubbed: restore alone must keep the erasure.
    offsite = Path(shutil.copytree(backup_store(backend, store, tmp_path / "offsite")["backup"], tmp_path / "copied"))
    server = _server(backend, store)
    late = _capture(server.tools, "I started learning the cello.")
    second = backup_store(backend, store)["backup"]
    opened = []
    real_tools = backup_module._tools
    monkeypatch.setattr(backup_module, "_tools", lambda *a: opened.append(a[1]) or real_tools(*a))

    # Only the backup that holds the late note opens an engine; the oldest is already clean of it.
    assert server.tools.forget(TENANT, late)["backups"] == {"scrubbed": 3, "failed": 0}
    assert [Path(p).parent for p in opened] == [Path(second)]
    opened.clear()
    # The registered --to backup is scrubbed like the ones beside the store.
    assert server.tools.forget(TENANT, secret)["backups"] == {"scrubbed": 3, "failed": 0}
    assert sorted(Path(p).parent for p in opened) == sorted([Path(oldest), tmp_path / "offsite", Path(second)])
    server.close()
    for backup in (oldest, second):
        verify_backup(backup)
        assert secret not in _contents(backend, Path(backup, store.name))
    assert late not in _contents(backend, Path(second, store.name))

    for backup in (oldest, offsite, second):
        restore_store(backend, store, backup)
        restored = _contents(backend, store)
        assert kept in restored and secret not in restored and late not in restored
        assert "31-07-44" not in json.dumps(export_store(backend, store)["evidence"])


def _payload_copies(root, object_cid):
    return [p for p in Path(root).rglob("*") if p.is_file() and (
        p.name == object_cid or (p.name == ".keys.json" and object_cid in p.read_text()))]


@pytest.mark.parametrize("encryption", ["none", "aesgcm"])
@pytest.mark.parametrize("backend", ["local", "sqlite"])
def test_forget_removes_the_payload_from_every_backup_and_restore_keeps_it_gone(tmp_path, monkeypatch, backend,
                                                                                 encryption):
    monkeypatch.setenv("MNEMOSYNE_OBJECT_STORE_ENCRYPTION", encryption)
    store = _store(tmp_path, backend)
    server = _server(backend, store)
    payload = b"private scan of my passport " * 200
    blob = server.tools.ingest(TENANT, USER, "user", "file", data=payload,
                               media_type="application/octet-stream", modality="file")["cid"]
    kept = _capture(server.tools, "I keep bees on the roof.")
    server.close()
    object_cid = hashlib.sha256(payload).hexdigest()
    backups = [backup_store(backend, store)["backup"] for _ in range(2)]
    assert all(_payload_copies(backup, object_cid) for backup in backups)

    server = _server(backend, store)
    result = server.tools.forget(TENANT, blob)
    server.close()

    assert result["erased"] and result["backups"] == {"scrubbed": 2, "failed": 0}
    later = backup_store(backend, store)["backup"]  # a backup made now copies no payload only a tombstone names
    for backup in (*backups, later):
        verify_backup(backup)
        assert _payload_copies(backup, object_cid) == []
    for backup in (*backups, later):
        restore_store(backend, store, backup)
        restored = _contents(backend, store)
        assert kept in restored and blob not in restored
        server = _server(backend, store)
        try:
            with pytest.raises(KeyError):
                server.tools.get(TENANT, blob)
            scheme = "local-object+aesgcm" if encryption == "aesgcm" else "local-object"
            assert not server.tools.ingestion.object_store.exists(f"{scheme}://sha256/{object_cid}")
        finally:
            server.close()


def test_a_payload_written_after_the_store_snapshot_stays_out_of_the_backup(tmp_path, monkeypatch):
    import mnemosyne.backup as backup_module

    store = _store(tmp_path, "sqlite")
    server = _server("sqlite", store)
    _capture(server.tools, "An old note.")
    payload = b"a scan taken while the backup ran " * 200
    original = backup_module.sqlite_online_backup
    written = []

    def copy_then_write(*args, **kwargs):
        original(*args, **kwargs)
        if not written:  # the store copy is taken; a client writes before the objects are copied
            written.append(server.tools.ingest(TENANT, USER, "user", "file", data=payload,
                                               media_type="application/octet-stream", modality="file")["cid"])

    monkeypatch.setattr(backup_module, "sqlite_online_backup", copy_then_write)
    backup = backup_store("sqlite", store)["backup"]
    monkeypatch.undo()
    object_cid = hashlib.sha256(payload).hexdigest()
    assert (store.parent / "objects" / object_cid[:2] / object_cid).is_file()
    # Its row is not in the backup's store copy, so a forget could never find this copy: it is not made.
    verify_backup(backup)
    assert _payload_copies(backup, object_cid) == [] and written[0] not in _contents("sqlite", Path(backup, "memory"))
    server.close()


def test_residue_cleanup_removes_erased_payloads_older_forgets_left_in_backups(tmp_path):
    from mnemosyne.residue import residue_cleanup

    store = _store(tmp_path, "sqlite")
    server = _server("sqlite", store)
    payload = b"an old forget left this scan behind " * 200
    blob = server.tools.ingest(TENANT, USER, "user", "file", data=payload,
                               media_type="application/octet-stream", modality="file")["cid"]
    backup = backup_store("sqlite", store)["backup"]
    server.tools.engine.forget(TENANT, blob)  # below the facade: no shred, no backup scrub
    object_cid = hashlib.sha256(payload).hexdigest()
    assert _payload_copies(backup, object_cid)

    store_objects = server.tools.ingestion.object_store
    dry = residue_cleanup(server.tools.engine, object_store=store_objects)
    assert dry["counts"]["erased_objects"] == 1 and dry["counts"]["backup_erased_objects"] == 1
    report = residue_cleanup(server.tools.engine, apply=True, skip_compaction=True, object_store=store_objects)
    server.close()

    assert report["after"]["erased_objects"] == 0 and report["after"]["backup_erased_objects"] == 0
    assert _payload_copies(backup, object_cid) == [] and _payload_copies(store.parent / "objects", object_cid) == []
    verify_backup(backup)
