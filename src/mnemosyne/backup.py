"""Consistent backups of a Local or SQLite memory store, and restores that keep later erasures.

A backup copies every file the store's memory lives in: the store itself (a JSON file, or a
directory of per-tenant SQLite files with its skill library), its runtime state and the object
payloads (with their keys) that the copied store's live rows point at. Restore re-applies, from
the current store, every erasure made after the backup; and forgetting memory scrubs every
backup of the store, erased payloads included, so neither a copy nor a restore brings back what
the owner asked to forget.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from collections.abc import Iterable
from contextlib import ExitStack, closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mnemosyne._file_lock import exclusive_file_lock
from mnemosyne.storage import _atomic_write_bytes

SCHEMA = "mnemosyne.backup.v1"
MANIFEST = "manifest.json"
_SCRUB_LOCK = "scrub.lock"
# Inside <store dir>/backups: every backup this store made, --to targets included, so forget reaches them all.
_REGISTRY = "registry.json"
_SQLITE_MAGIC = b"SQLite format 3\x00"
_OBJECT_PREFIXES = ("local-object://sha256/", "local-object+aesgcm://sha256/",
                    "s3-object://sha256/", "s3-object+aesgcm://sha256/")
_OBJECT_KEYS = ".keys.json"  # JsonKeyManager's default file inside the object store
# Per-process side files: SQLite rebuilds its journals from a consistent snapshot.
_TRANSIENT_SUFFIXES = ("-wal", "-shm", "-journal", ".lock", ".tmp")


def _skills_path(backend, store):
    return (store if backend == "sqlite" else store.parent) / "skills.sqlite"


def data_paths(backend: str, store: Path) -> list[Path]:
    """Every live path holding this store's memory, in the order a consistent copy takes them."""
    if backend not in {"local", "sqlite"}:
        raise ValueError("Back up a Postgres store with pg_dump or point-in-time recovery")
    store = Path(store).expanduser().resolve()
    for name, default in (("MNEMOSYNE_OBJECT_STORE", store.parent / "objects"),
                          ("MNEMOSYNE_SKILLS_DB", _skills_path(backend, store))):
        configured = os.environ.get(name)
        if configured and Path(configured).expanduser().resolve() != default:
            raise ValueError(f"{name} keeps part of this memory outside {store.parent}; unset it to back up "
                             "and restore the whole store")
    names = [store.name, store.name + ".runtime.json"]
    if backend == "local":  # a SQLite store keeps its skill library inside its own directory
        names += ["skills.sqlite", "frameworks.sqlite", "skill-sources", "framework-cache"]
    # Objects last, filtered by the store copy: one written after the snapshot is left out, never missing.
    return [store.parent / name for name in [*names, "objects"]]


def _files(path: Path) -> list[Path]:
    found = sorted(path.rglob("*")) if path.is_dir() else [path]
    return [item for item in found
            if item.is_file() and not item.is_symlink() and not item.name.endswith(_TRANSIENT_SUFFIXES)]


def _is_sqlite(path: Path) -> bool:
    with path.open("rb") as handle:
        return handle.read(16) == _SQLITE_MAGIC


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _object_cid(pointer: Any) -> str | None:
    """The payload cid of an object-store pointer (local or S3, plain or encrypted), else None."""
    if not isinstance(pointer, str):
        return None
    for prefix in _OBJECT_PREFIXES:
        cid = pointer.removeprefix(prefix)
        if cid != pointer and _is_cid(cid):
            return cid
    return None


def _is_cid(name: str) -> bool:
    return len(name) == 64 and all(ch in "0123456789abcdef" for ch in name)


def _object_refs(backend: str, store_copy: Path) -> dict[str, set[tuple[str, str]]] | None:
    """Payload cid -> (tenant, branch) of the copied store's non-erased rows pointing at it; None when unreadable."""
    refs: dict[str, set[tuple[str, str]]] = {}

    def collect(rows):
        for tenant, branch, pointer in rows:
            if cid := _object_cid(pointer):
                refs.setdefault(cid, set()).add((tenant, branch))

    try:
        if backend == "sqlite":
            for db in sorted(store_copy.glob("*.db")):
                with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro&immutable=1", uri=True)) as conn:
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='evidence'").fetchone():
                        collect(conn.execute("SELECT tenant_id, branch, content_pointer FROM evidence "
                                             "WHERE erased = 0 AND content_pointer != ''"))
        elif store_copy.is_file():
            data = json.loads(store_copy.read_text(encoding="utf-8"))
            collect((row.get("tenant_id"), row.get("branch") or "main", row.get("content_pointer"))
                    for row in data.get("evidence", []) if isinstance(row, dict) and not row.get("erased"))
    except (OSError, ValueError, AttributeError, sqlite3.Error):
        return None
    return refs


def _live_object_cids(backend: str, store_copy: Path) -> set[str] | None:
    """Payload cids the copied store's non-erased evidence points at; None when it cannot be read."""
    refs = _object_refs(backend, store_copy)
    return None if refs is None else set(refs)


def _copy_objects(source: Path, target: Path, keep: set[str] | None) -> list[Path]:
    """Copy the object store; with ``keep``, only those payloads and their keys. Returns the copies."""
    copies = []
    for item in _files(source):
        relative = item.relative_to(source)
        copy = target / relative
        copy.parent.mkdir(parents=True, exist_ok=True)
        try:
            if keep is not None and relative.parts == (_OBJECT_KEYS,):
                data = json.loads(item.read_text(encoding="utf-8"))
                data["keys"] = {key_id: record for key_id, record in data["keys"].items()
                                if isinstance(record, dict) and record.get("cid") in keep}
                _atomic_write_bytes(copy, json.dumps(data, sort_keys=True, indent=2).encode("utf-8"))
            elif keep is not None and len(relative.parts) == 2 and _is_cid(item.name) and item.name not in keep:
                continue  # unreferenced: erased, tombstoned, or written after the store snapshot
            else:
                shutil.copyfile(item, copy)
        except FileNotFoundError:  # shredded while the backup ran
            copy.unlink(missing_ok=True)
            continue
        except (ValueError, KeyError, AttributeError, TypeError):  # an unreadable key file is copied as it is
            shutil.copyfile(item, copy)
        copies.append(copy)
    return copies


def _drop_objects(backup: Path, cids: set[str]) -> bool:
    """Remove these payloads and their keys from a backup's object store; whether anything changed."""
    changed = False
    objects = backup / "objects"
    for cid in sorted(cids):
        path = objects / cid[:2] / cid
        if path.is_file():
            path.unlink()
            changed = True
    keys = objects / _OBJECT_KEYS
    if cids and keys.is_file():
        try:
            data = json.loads(keys.read_text(encoding="utf-8"))
            kept = {key_id: record for key_id, record in data["keys"].items()
                    if not (isinstance(record, dict) and record.get("cid") in cids)}
        except (ValueError, KeyError, AttributeError, TypeError):
            return changed  # not a key file this module wrote; the payload is gone either way
        if len(kept) != len(data["keys"]):
            _atomic_write_bytes(keys, json.dumps({**data, "keys": kept}, sort_keys=True, indent=2).encode("utf-8"))
            changed = True
    return changed


def _check_integrity(conn: sqlite3.Connection, path: Path) -> None:
    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise ValueError(f"SQLite integrity check failed for {path}")


def sqlite_online_backup(source: Path, destination: Path, conn: sqlite3.Connection | None = None) -> None:
    """Copy a SQLite file through the online backup API: consistent while other processes write it."""
    os.close(os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    reader = conn or sqlite3.connect(str(source), timeout=30.0)
    target = sqlite3.connect(str(destination), timeout=30.0)
    try:
        reader.backup(target)
        _check_integrity(target, destination)
    finally:
        target.close()
        if conn is None:
            reader.close()


def _private(directory: Path) -> None:
    directory.chmod(0o700)
    for path in directory.rglob("*"):
        path.chmod(0o700 if path.is_dir() else 0o600)


def _write_manifest(directory: Path, manifest: dict[str, Any]) -> None:
    _atomic_write_bytes(directory / MANIFEST, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def _seal(directory: Path, backend: str, store: Path, owner: dict | None, created_at: datetime,
          files: dict[str, str], *, partial: bool = False) -> dict[str, Any]:
    from mnemosyne.buildinfo import build_version

    _private(directory)
    manifest = {"schema": SCHEMA, "backend": backend, "store": str(store), "owner": owner,
                "created_at": created_at.isoformat(), "mnemosyne_version": build_version(), "files": files}
    if partial:
        manifest["partial"] = True
    _write_manifest(directory, manifest)
    return {"backup": str(directory), "created_at": manifest["created_at"], "files": len(files)}


def backup_store(backend: str, store: Path, destination: Path | None = None, *,
                 owner: dict | None = None) -> dict[str, Any]:
    """Snapshot the store into ``destination`` (default ``<store dir>/backups/<UTC stamp>``)."""
    store = Path(store).expanduser().resolve()
    paths = data_paths(backend, store)
    if not store.exists():
        raise ValueError(f"No memory store at {store}")
    created_at = datetime.now(UTC)
    target = (Path(destination).expanduser().resolve() if destination is not None
              else store.parent / "backups" / created_at.strftime("%Y%m%dT%H%M%S%fZ"))
    if any(target == path or path in target.parents for path in paths):
        raise ValueError("Choose a backup location outside the memory store")
    return _snapshot(backend, store, paths, target, owner, created_at)


def backup_tenant_file(source: Path, stamp: str) -> Path:
    """A pre-maintenance copy participates in erasure, never in whole-store restore."""
    source = source.resolve()
    store = source.parent
    key = hashlib.sha256(os.fsencode(source)).hexdigest()[:16]
    target = store.parent / "backups" / f"compact-{key}-{stamp}"
    _snapshot("sqlite", store, [source], target, None, datetime.now(UTC), partial=True)
    return target / store.name / source.name


def _snapshot(backend, store, paths, target, owner, created_at, *, partial=False):
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    target.mkdir(mode=0o700)  # an existing backup is never overwritten
    files: dict[str, str] = {}
    # Listed (provisional manifest) and locked before the first copy: a forget that lands mid-copy
    # waits on the lock, then scrubs the sealed backup, so the copy cannot keep what it erased. A failed
    # copy is removed under the same lock, so no scrub ever sees it half made.
    with exclusive_file_lock(target / _SCRUB_LOCK):
        try:
            _write_manifest(target, {"schema": SCHEMA, "backend": backend, "store": str(store),
                                     "created_at": created_at.isoformat(), "files": {}, "partial": partial})
            _register(backend, store, target)
            for path in paths:
                if not partial and path.name == "objects":
                    # Only what the store copy's live rows point at: a payload written after the store
                    # snapshot, or one an erasure left behind, would be a copy no forget can find.
                    keep = _live_object_cids(backend, target / store.name)
                    for copy in _copy_objects(path, target / "objects", keep):
                        files[copy.relative_to(target).as_posix()] = _sha256(copy)
                    continue
                for source in _files(path):
                    relative = source.relative_to(store.parent)
                    copy = target / relative
                    copy.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        if _is_sqlite(source):
                            sqlite_online_backup(source, copy)
                        else:
                            shutil.copyfile(source, copy)
                    except FileNotFoundError:  # shredded while the backup ran
                        copy.unlink(missing_ok=True)
                        continue
                    files[relative.as_posix()] = _sha256(copy)
            if partial and not files:
                raise FileNotFoundError(paths[0])
            return _seal(target, backend, store, owner, created_at, files, partial=partial)
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise


def _registry(store: Path) -> Path:
    return store.parent / "backups" / _REGISTRY


def _registry_entries(path: Path) -> list[dict[str, str]]:
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except ValueError:  # damaged: start over rather than lose every later registration
        return []
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


def _register(backend: str, store: Path, target: Path) -> None:
    """Record ``target`` as a backup of ``store``, wherever it was written."""
    path = _registry(store)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # The device tells a deleted backup from one on a drive not mounted now (its empty mount point remains).
    entry = {"backend": backend, "store": str(store), "path": str(target), "device": target.stat().st_dev}
    with exclusive_file_lock(path.with_suffix(".lock")):
        entries = _registry_entries(path)
        if entry not in entries:
            _atomic_write_bytes(path, json.dumps([*entries, entry], indent=2).encode("utf-8"))


def backup_locations(backend: str, store: Path, *, include_partial: bool = False) -> tuple[list[Path], list[str]]:
    """This store's backups, oldest first, and the registered ones that cannot be reached now.

    A backup is found beside the store (``backups/``) or through the registry, which also lists the
    ``--to`` targets. A registered folder that is gone from a parent on the device it was written to was
    deleted by its owner and leaves the registry; one under a missing parent or a parent on another device
    (an unmounted drive, or its empty mount point) or without a readable manifest is unreachable, reported
    rather than assumed clean.
    """
    store = Path(store).expanduser().resolve()
    candidates = {manifest.parent for manifest in (store.parent / "backups").glob(f"*/{MANIFEST}")}
    unreachable: list[str] = []
    registry = _registry(store)
    if registry.is_file():
        with exclusive_file_lock(registry.with_suffix(".lock")):
            entries = _registry_entries(registry)
            kept = []
            for entry in entries:
                ours = entry.get("backend") == backend and entry.get("store") == str(store)
                target = Path(str(entry.get("path")))
                try:
                    if ours and not (target / MANIFEST).is_file():
                        if (target.parent.is_dir() and not target.exists()
                                and target.parent.stat().st_dev == entry.get("device", target.parent.stat().st_dev)):
                            continue
                        unreachable.append(str(target))
                    elif ours:
                        candidates.add(target)
                except OSError:
                    unreachable.append(str(target))
                kept.append(entry)
            if kept != entries:
                _atomic_write_bytes(registry, json.dumps(kept, indent=2).encode("utf-8"))
    found = []
    for directory in candidates:
        try:
            data = json.loads((directory / MANIFEST).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("backend") == backend and Path(str(data.get("store"))).name == store.name:
            if include_partial or not data.get("partial"):
                found.append((str(data.get("created_at")), directory))
    return [path for _, path in sorted(found)], sorted(unreachable)


def list_backups(backend: str, store: Path) -> list[Path]:
    """This store's reachable backups, beside it or registered elsewhere, oldest first."""
    return backup_locations(backend, store)[0]


def verify_backup(directory: Path) -> dict[str, Any]:
    """The backup's manifest, once every listed file matches its hash and every SQLite copy is intact."""
    directory = Path(directory).expanduser().resolve()
    try:
        manifest = json.loads((directory / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"No readable backup manifest in {directory}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA or not isinstance(manifest.get("files"), dict):
        raise ValueError(f"Unsupported backup manifest in {directory}")
    for relative, digest in manifest["files"].items():
        path = (directory / relative).resolve()
        if directory not in path.parents or not path.is_file() or _sha256(path) != digest:
            raise ValueError(f"Backup file {relative} is missing or does not match its manifest")
        if _is_sqlite(path):
            conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
            try:
                _check_integrity(conn, path)
            finally:
                conn.close()
    return manifest


def _quiesce(backend: str, store: Path, paths: list[Path], stack: ExitStack) -> dict[Path, sqlite3.Connection]:
    """Hold every live SQLite file of the store, refusing while any client has one open."""
    if backend == "local":
        from mnemosyne.engine import LocalMemoryEngine

        stack.enter_context(LocalMemoryEngine.store_lock(store))
    locks = {}
    for path in paths:
        for file in _files(path):
            if not _is_sqlite(file):
                continue
            conn = sqlite3.connect(str(file), timeout=0, isolation_level=None)
            stack.callback(conn.close)
            try:
                conn.execute("PRAGMA locking_mode=EXCLUSIVE")
                # Leaving WAL needs sole access, so this fails while any client has the file open. A memory
                # journal also means closing this handle after the swap leaves the restored files untouched.
                if conn.execute("PRAGMA journal_mode=MEMORY").fetchone()[0] != "memory":
                    raise sqlite3.OperationalError("journal mode unchanged")
                conn.execute("BEGIN EXCLUSIVE")
                conn.execute("COMMIT")
            except sqlite3.OperationalError as exc:
                raise ValueError(f"{file} is in use. Stop every Mnemosyne client of this store (MCP servers, "
                                 "'mneme profile serve', workers), then restore again.") from exc
            locks[file] = conn
    return locks


def _restore_rows(engine, locks=None):
    """Read identities and deletion receipts under the restore locks. Never load SQL audit or payload history."""
    if not hasattr(engine, "root_dir"):
        return ([(e.tenant_id, e.branch or "main", e.cid) for e in engine.evidence.values() if not e.erased],
                [(b.get("tenant_id"), b.get("name")) for b in engine._export_branches()], engine.deletion_log)

    evidence, branches, deleted = [], [], []
    for path in engine._iter_tenant_db_paths():
        conn, owned = (locks[path], False) if locks is not None else engine._borrow_conn(path)
        try:
            owners = conn.execute("SELECT tenant_id, name FROM branches ORDER BY rowid").fetchall()
            if not owners:  # The system database can have no tenant or branches.
                if conn.execute("SELECT 1 FROM evidence UNION ALL SELECT 1 FROM deletion_log LIMIT 1").fetchone():
                    raise ValueError("missing tenant ownership for evidence or deletion receipts")
                continue
            if engine._tenant_db_path(owners[0][0]) != path:
                raise ValueError("tenant database ownership mismatch")
            tenant = owners[0][0]
            engine._validate_tenant_file_owner(conn, tenant)
            branches.extend(map(tuple, owners))
            for owner, branch, cid in conn.execute("SELECT tenant_id, branch, cid FROM evidence WHERE erased=0 ORDER BY rowid"):
                if owner != tenant:
                    raise ValueError("tenant database ownership mismatch")
                evidence.append((owner, branch or "main", cid))
            if locks is not None:  # only the live deletion history drives replay
                for (record,) in conn.execute("SELECT record FROM deletion_log WHERE tenant_id=? ORDER BY seq", (tenant,)):
                    row = json.loads(record)
                    if row.get("tenant_id", tenant) != tenant:
                        raise ValueError("deletion receipt ownership mismatch")
                    deleted.append(row)
        finally:
            if owned:
                conn.close()
    return evidence, branches, deleted


def _tools(backend: str, store: Path, objects: Path):
    from mnemosyne.mcp_server import MnemosyneMcpServer

    from mnemosyne.experience.integration import configure_learning

    server = MnemosyneMcpServer(backend=backend, store_path=str(store), object_store=str(objects))
    # A host may pin its live library in the environment. Erasure replay and
    # backup scrubbing must use only the staged copy, even if it is empty.
    configure_learning(server.engine, skills_db=_skills_path(backend, store))
    return server


def _reapply(tools: Any, live: tuple, since: datetime) -> dict[str, int]:
    """Repeat on the restored store each erasure and branch discard the current store records."""
    from mnemosyne.security import TrustTier

    evidence, old_branches, deletion_log = live
    present, branches = set(evidence), set(old_branches)
    tenants = {key[0] for key in present} | {row.get("tenant_id") for row in deletion_log}
    # A tombstone's record keeps its cid; a legal hard delete keeps only an unlinkable id, so a
    # missing row counts as hard-deleted only in a tenant that hard-deleted since the backup.
    tombstoned_by = {(row.get("tenant_id"), row.get("evidence_cid")): row.get("requested_by") or "user"
                     for row in deletion_log if row.get("erasure_mode") != "hard_delete_legal"}
    hard_by: dict[str, set[str]] = {}
    for row in deletion_log:
        if row.get("erasure_mode") == "hard_delete_legal" and datetime.fromisoformat(str(row.get("at"))) >= since:
            hard_by.setdefault(row.get("tenant_id"), set()).add(row.get("requested_by") or "user")
    restored, restored_branches, _ = _restore_rows(tools.engine)
    report = {"discarded_branches": 0, "tombstoned": 0, "hard_deleted": 0, "kept_missing_from_current": 0}
    for tenant, name in restored_branches:
        if tenant in tenants and name != "main" and (tenant, name) not in branches:
            tools.discard(name, role="operator", source_trust_tier=int(TrustTier.USER_AUTHORED), tenant_id=tenant)
            report["discarded_branches"] += 1
    for tenant, branch, cid in restored:
        if (tenant, branch, cid) in present or tools.engine.get_evidence(tenant, cid, branch) is None:
            continue
        if (tenant, cid) in tombstoned_by:
            mode, requested_by = "tombstone_recompute", tombstoned_by[(tenant, cid)]
        elif tenant in hard_by:
            mode, requested_by = "hard_delete_legal", "legal" if "legal" in hard_by[tenant] else min(hard_by[tenant])
        else:  # no erasure explains it: the current store lost it, so the backup's copy is kept
            report["kept_missing_from_current"] += 1
            continue
        outcome = tools.forget(tenant, cid, branch=branch, requested_by=requested_by, erasure_mode=mode,
                               all_branches=False)
        if not outcome.get("erased"):
            raise ValueError(f"Could not re-apply the erasure of {cid} on branch {branch}: {outcome.get('reason')}")
        report["tombstoned" if mode == "tombstone_recompute" else "hard_deleted"] += 1
    return report


def _skill_ids(conn: sqlite3.Connection) -> set[str] | None:
    try:
        return {row[0] for row in conn.execute("SELECT skill_id FROM skill_revisions")}
    except sqlite3.OperationalError:
        return None


def _replay(backend: str, store: Path, staging: Path, locks: dict[Path, sqlite3.Connection],
            since: datetime) -> dict[str, Any]:
    if not store.exists():
        return {"current_store": "absent"}
    from mnemosyne.engine import LocalMemoryEngine
    from mnemosyne.sqlite_engine import SqliteEngine

    try:
        # _quiesce already holds each live file exclusively.
        with closing(SqliteEngine(store) if backend == "sqlite" else LocalMemoryEngine(store_path=store, read_only=True)) as engine:
            live = _restore_rows(engine, locks)
    except Exception as exc:
        raise ValueError("The current store cannot be read, so erasures made after this backup cannot be "
                         "re-applied. Restore with --skip-erasure-replay to proceed anyway.") from exc
    server = _tools(backend, staging / store.name, staging / "objects")
    try:
        report: dict[str, Any] = _reapply(server.tools, live, since)
    finally:
        server.close()
    skills = _skills_path(backend, store)
    staged = staging / skills.relative_to(store.parent)
    keep = _skill_ids(locks[skills]) if skills in locks else None
    if keep is not None and staged.is_file():
        from mnemosyne.skills import SkillStore

        conn = sqlite3.connect(staged)
        try:
            forgotten = _skill_ids(conn) or set()
        finally:
            conn.close()
        for skill_id in sorted(forgotten - keep):
            SkillStore.at(staged).forget(skill_id)
        report["forgotten_skills"] = len(forgotten - keep)
    return report


def restore_store(backend: str, store: Path, backup: Path, *, owner: dict | None = None,
                  replay_erasures: bool = True) -> dict[str, Any]:
    """Replace the store with ``backup``; the current files become a backup of their own, never deleted."""
    store, backup = Path(store).expanduser().resolve(), Path(backup).expanduser().resolve()
    paths = data_paths(backend, store)
    stamp = datetime.now(UTC)
    staging = store.parent / f".restore-{stamp.strftime('%Y%m%dT%H%M%S%fZ')}"
    store.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staging.mkdir(mode=0o700)
    try:
        with exclusive_file_lock(backup / _SCRUB_LOCK):
            manifest = verify_backup(backup)
            if manifest.get("partial"):
                raise ValueError("A single database snapshot cannot replace a whole memory store")
            if manifest.get("backend") != backend:
                raise ValueError(f"This backup holds a {manifest.get('backend')} store, not {backend}")
            if owner is not None and manifest.get("owner") not in (None, owner):
                raise ValueError("This backup belongs to another profile owner")
            original = Path(str(manifest["store"])).name
            for relative in manifest["files"]:
                head, _, rest = relative.partition("/")
                if head in (original, original + ".runtime.json"):  # the store may have a new name
                    head = store.name + head[len(original):]
                copy = staging / head / rest if rest else staging / head
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(backup / relative, copy)
        _private(staging)
        since = datetime.fromisoformat(str(manifest["created_at"]))
        with ExitStack() as stack:
            locks = _quiesce(backend, store, paths, stack)
            report = (_replay(backend, store, staging, locks, since) if replay_erasures
                      else {"erasure_replay": "skipped"})
            aside = _swap(backend, store, paths, staging, owner, stamp)
        return {"restored": str(backup), "store": str(store), "previous": aside, "erasures": report}
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _swap(backend: str, store: Path, paths: list[Path], staging: Path, owner: dict | None,
          stamp: datetime) -> str | None:
    """Install the staged files; the current ones become ``backups/pre-restore-<stamp>``."""
    aside = store.parent / "backups" / f"pre-restore-{stamp.strftime('%Y%m%dT%H%M%S%fZ')}"
    aside.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    moves: list[tuple[Path, Path]] = []
    created = False
    try:
        for live in paths:
            # The current object store is the record of every shred since the backup, so it stays.
            if live.name == "objects" and live.exists():
                continue
            if live.exists():
                if not created:
                    aside.mkdir(mode=0o700)
                    created = True
                live.rename(aside / live.name)
                moves.append((aside / live.name, live))
            staged = staging / live.name
            if staged.exists():
                staged.rename(live)
                moves.append((live, staged))
        if not created:
            return None
        files = {path.relative_to(aside).as_posix(): _sha256(path) for path in _files(aside)}
        return _seal(aside, backend, store, owner, stamp, files)["backup"]
    except BaseException:
        for current, previous in reversed(moves):
            current.rename(previous)
        if created:
            (aside / MANIFEST).unlink(missing_ok=True)
            aside.rmdir()
        raise


def _holds(backend: str, backup: Path, store_name: str, tenant_id: str, cid: str, branches: list[str]) -> bool:
    """Whether ``backup`` may hold anything of ``cid``; one that cannot is already clean of it.

    Conservative, never a false "no": a JSON store or runtime file naming the cid anywhere, an evidence
    row of it on an erased branch (tombstoned or not), or a tenant database that cannot be read all count.
    """
    needle = cid.encode()
    for name in (store_name, store_name + ".runtime.json"):
        path = backup / name
        if path.is_file() and needle in path.read_bytes():
            return True
    if backend != "sqlite":
        return False
    from mnemosyne.journal import safe_tenant_filename

    db = backup / store_name / safe_tenant_filename(tenant_id, ".db")
    if not db.is_file():
        return False
    try:
        # immutable: no lock or side file, so the sealed copy's hash is untouched; the scrub lock is held.
        conn = sqlite3.connect(f"{db.as_uri()}?mode=ro&immutable=1", uri=True)
        try:
            marks = ", ".join("?" * len(branches))
            return conn.execute(f"SELECT 1 FROM evidence WHERE tenant_id = ? AND branch IN ({marks}) AND cid = ? "
                                "LIMIT 1", (tenant_id, *branches, cid)).fetchone() is not None
        finally:
            conn.close()
    except sqlite3.Error:
        return True


def _engine_backups(engine: Any) -> tuple[str, Path, list[Path], list[str]] | None:
    """The engine's backend, store, reachable backups and unreachable registered ones; None when it has none."""
    root = getattr(engine, "root_dir", None)
    backend, store = ("sqlite", root) if root is not None else ("local", getattr(engine, "store_path", None))
    if store is None:
        return None
    store = Path(store).expanduser().resolve()
    backups, unreachable = backup_locations(backend, store, include_partial=True)
    return (backend, store, backups, unreachable) if backups or unreachable else None


def _reseal(backup: Path, manifest: dict[str, Any]) -> None:
    files = {relative: _sha256(backup / relative)
             for relative in manifest["files"] if (backup / relative).is_file()}
    # Side files the scrub's engine opened (journals, a queue) are not part of the backup.
    for path in backup.rglob("*"):
        relative = path.relative_to(backup).as_posix()
        if path.is_file() and relative not in files and relative not in (MANIFEST, _SCRUB_LOCK):
            path.unlink()
    _write_manifest(backup, {**manifest, "files": files, "scrubbed_at": datetime.now(UTC).isoformat()})


def scrub_backups(engine: Any, tenant_id: str, cid: str, branches: list[str], erasure_mode: str,
                  requested_by: str, pointers: Iterable[str] = ()) -> dict[str, Any] | None:
    """Apply one erasure to every reachable backup of the engine's store; None when it has none.

    Only backups that may hold the cid open an engine and are resealed (see ``_holds``); the others
    already lack it and count as scrubbed, so a forget costs a cheap check per backup, not a scrub.
    ``pointers`` are the erased payloads no live row still needs: they leave every backup's object
    store whether or not its store copy holds the cid (a payload can outlive its row there).
    shortcut: a Local backup's check still reads its JSON files; keep a cid index in the manifest
    if Local backups grow large.
    """
    found = _engine_backups(engine)
    if found is None:
        return None
    backend, store, backups, unreachable = found
    cids = {object_cid for pointer in pointers if (object_cid := _object_cid(pointer))}
    report: dict[str, Any] = {"scrubbed": 0, "failed": 0}
    if unreachable:  # registered elsewhere and not reachable now: the erasure did not reach them
        report["unreachable"] = unreachable
    for backup in backups:
        try:
            with exclusive_file_lock(backup / _SCRUB_LOCK):
                manifest = json.loads((backup / MANIFEST).read_text(encoding="utf-8"))
                dropped = _drop_objects(backup, cids)
                if not _holds(backend, backup, store.name, tenant_id, cid, branches):
                    if dropped:
                        _reseal(backup, manifest)
                    report["scrubbed"] += 1
                    continue
                try:
                    if (backup / store.name).exists():
                        server = _tools(backend, backup / store.name, backup / "objects")
                        try:
                            for branch in branches:
                                try:
                                    outcome = server.tools.forget(tenant_id, cid, branch=branch,
                                                                  requested_by=requested_by,
                                                                  erasure_mode=erasure_mode, all_branches=False)
                                except ValueError as exc:  # a branch made after this backup holds nothing here
                                    if not str(exc).startswith("unknown branch"):
                                        raise
                                    continue
                                if not outcome.get("erased") and outcome.get("reason") != "evidence_not_found":
                                    raise ValueError(outcome.get("reason"))
                        finally:
                            server.close()
                finally:
                    # Reseal even after a failed scrub: opening the engine may have rewritten files, and an
                    # unsealed backup would no longer verify or restore.
                    _reseal(backup, manifest)
            report["scrubbed"] += 1
        except Exception:  # noqa: BLE001 - one damaged backup must not hide the others' state
            if backup.exists():  # a backup whose copy failed and was removed holds nothing
                report["failed"] += 1
    return report


def scrub_backup_objects(engine: Any, pointers: Iterable[str], *, apply: bool = True) -> int:
    """Erased payloads (``pointers`` no live row needs) still in the engine's backups; removed with ``apply``.

    The residue path for payloads an erasure shredded without reaching the backups (older forgets, or
    a tombstone written outside the forget facade). Returns how many payload copies were found.
    """
    found = _engine_backups(engine)
    cids = {object_cid for pointer in pointers if (object_cid := _object_cid(pointer))}
    if found is None or not cids:
        return 0
    count = 0
    for backup in found[2]:
        try:
            with exclusive_file_lock(backup / _SCRUB_LOCK):
                held = {cid for cid in cids if (backup / "objects" / cid[:2] / cid).is_file()}
                count += len(held)
                if apply and _drop_objects(backup, cids):
                    _reseal(backup, json.loads((backup / MANIFEST).read_text(encoding="utf-8")))
        except (OSError, ValueError):  # a backup removed or damaged meanwhile: its copies are not counted
            continue
    return count


def scrub_discarded_objects(engine: Any, unneeded: Iterable[str] | None = None, *,
                            referenced: set[str] | None = None, apply: bool = True) -> int:
    """Payloads no live row needs that a backup keeps only for rows on branches since discarded.

    Pass the discarded payloads as ``unneeded`` pointers, or, to sweep, every payload cid some live row
    names as ``referenced``. A payload a backup row on ``main`` or on a branch the store still has points
    at stays: that row may be one the current store lost, and the backup its only copy. Returns how many
    payload copies were found; removed (and the backup resealed) with ``apply``.
    """
    found = _engine_backups(engine)
    if found is None:
        return 0
    backend, store, backups, _ = found
    wanted = None if unneeded is None else {cid for pointer in unneeded if (cid := _object_cid(pointer))}
    if wanted is not None and not wanted:
        return 0
    live_tenants = getattr(engine, "_all_tenant_ids", None)
    known = set(live_tenants()) if live_tenants is not None else None
    branches: dict[Any, set[str]] = {}

    def gone(tenant: Any, branch: Any) -> bool:
        if tenant not in branches:
            # Looking up an unknown SQLite tenant would create its database.
            names = engine.list_branches(tenant) if known is None or tenant in known else ()
            branches[tenant] = {"main", *names}
        return branch not in branches[tenant]

    count = 0
    for backup in backups:
        try:
            with exclusive_file_lock(backup / _SCRUB_LOCK):
                held = {path.name for path in (backup / "objects").glob("??/*")
                        if _is_cid(path.name) and path.is_file()}
                held = held & wanted if wanted is not None else held - (referenced or set())
                refs = _object_refs(backend, backup / store.name) if held else {}
                if refs is None:
                    continue  # an unreadable copy cannot show its payloads unneeded
                drop = {cid for cid in held if all(gone(*holder) for holder in refs.get(cid, ()))}
                count += len(drop)
                if apply and _drop_objects(backup, drop):
                    _reseal(backup, json.loads((backup / MANIFEST).read_text(encoding="utf-8")))
        except (OSError, ValueError):  # a backup removed or damaged meanwhile: its copies are not counted
            continue
    return count
