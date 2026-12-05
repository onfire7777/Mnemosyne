"""Externalized payloads: which stores share an object store, and discarding a branch together with its payloads.

One object store can hold the payloads of several stores: a JSON store and a SQLite root side by side, a
Postgres engine run with the default --store, or one --object-store or bucket configured for many. Each store
records itself in the object store's registry (``.stores/``) when it opens it or writes a payload, so a sweep
run from one store keeps every payload another registered store names, and shreds nothing while a registered
store cannot be read. A Postgres store is recorded by host, port, database and user, never by its password.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import suppress
from pathlib import Path
from typing import Any

# "service" names a pg_service.conf entry: without it a sweep would reach libpq's default database instead.
_PG_FIELDS = ("service", "host", "hostaddr", "port", "dbname", "user")
_NOT_THE_STORE = ("user", "device")  # how a store was reached, not which store it is


def _postgres_identity(dsn: str) -> dict[str, Any]:
    from psycopg.conninfo import conninfo_to_dict

    params = conninfo_to_dict(dsn)
    return {"backend": "postgres", **{key: str(params[key]) for key in _PG_FIELDS if params.get(key)}}


def store_identity(engine: Any) -> dict[str, Any] | None:
    """How another process finds this engine's store again; None for a store that lives only in memory."""
    dsn = getattr(engine, "dsn", None)
    if isinstance(dsn, str):
        return _postgres_identity(dsn)
    root = getattr(engine, "root_dir", None)
    backend, store = ("sqlite", root) if root is not None else ("local", getattr(engine, "store_path", None))
    if not isinstance(store, (str, os.PathLike)):
        return None
    store = Path(store).expanduser().resolve()
    entry: dict[str, Any] = {"backend": backend, "store": str(store)}
    with suppress(OSError):  # tells a deleted store from one on a drive not mounted now
        entry["device"] = store.parent.stat().st_dev
    return entry


def _same_store(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return ({k: v for k, v in a.items() if k not in _NOT_THE_STORE}
            == {k: v for k, v in b.items() if k not in _NOT_THE_STORE})


def _label(entry: dict[str, Any]) -> str:
    if entry.get("backend") == "postgres":
        return "postgres " + " ".join(f"{key}={entry[key]}" for key in _PG_FIELDS if key in entry)
    return str(entry.get("store"))


def register_store(engine: Any, object_store: Any) -> None:
    """Record the engine's store in the object store's registry (once: an entry already there is kept)."""
    entry = store_identity(engine)
    register = getattr(object_store, "register_store", None)
    if entry is not None and register is not None:
        register(entry)


def attach_object_store(engine: Any, object_store: Any) -> None:
    """Pair the engine with its object store; recorded there now if that directory exists, else on the first write."""
    with suppress(AttributeError):
        engine.object_store = object_store  # every branch discard (gate canaries, confirm) shreds through it
    # shortcut: an S3 store records itself on its first payload write (no request at open), so a store sharing a
    # bucket that has written nothing since this version is not seen by a sweep; register at open if that occurs.
    root = getattr(object_store, "root", None)
    if isinstance(root, (str, os.PathLike)) and Path(root).is_dir():
        with suppress(OSError, ValueError):  # a read-only object directory: nothing of ours can be written there
            register_store(engine, object_store)


# -- reading other stores --------------------------------------------------------------------------------------


class _Deleted(Exception):
    """A registered file store gone from a folder still on the device it was recorded on: its owner deleted it."""


def json_store_pointers(path: Path) -> set[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not (isinstance(data, dict) and isinstance(data.get("evidence"), list)):
        return set()  # a JSON file that is not a store (runtime state, a key file)
    return {pointer for row in data["evidence"]
            if isinstance(row, dict) and isinstance(pointer := row.get("content_pointer"), str) and pointer}


def sqlite_root_pointers(root: Path) -> set[str]:
    found: set[str] = set()
    for db in sorted(root.glob("*.db")):
        conn = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)  # live read: rows still in the WAL count
        try:
            found.update(row[0] for row in conn.execute(
                "SELECT DISTINCT content_pointer FROM evidence WHERE COALESCE(content_pointer, '') != ''"))
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
        finally:
            conn.close()
    return found


def postgres_pointers(cur: Any, *, erased_only: bool) -> set[str]:
    """Distinct evidence ``content_pointer`` values of every tenant (tombstoned rows only with ``erased_only``)."""
    from mnemosyne.postgres_engine import PostgresEngine

    found: set[str] = set()
    cur.execute("SELECT id FROM tenants")
    for (db_tenant_id,) in cur.fetchall():
        PostgresEngine._set_tenant(cur, db_tenant_id)  # row-level security shows one tenant at a time
        cur.execute(f"SELECT DISTINCT content_pointer FROM evidence WHERE tenant_id = %s {'AND erased ' * erased_only}"
                    "AND COALESCE(content_pointer, '') <> ''", (db_tenant_id,))
        found.update(row[0] for row in cur.fetchall())
    return found


def _registered_postgres_pointers(entry: dict[str, Any]) -> set[str]:
    import psycopg
    from psycopg.conninfo import make_conninfo

    # The registry holds no password: the configured DSN is used when it names this database, else libpq's own
    # sources (PGPASSWORD, ~/.pgpass, a trusted socket) decide whether this process may read it.
    dsn = os.environ.get("MNEMOSYNE_POSTGRES_DSN") or ""
    if not (dsn and _same_store(_postgres_identity(dsn), entry)):
        dsn = make_conninfo(**{key: entry[key] for key in _PG_FIELDS if key in entry})
    with psycopg.connect(dsn, connect_timeout=10) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            return postgres_pointers(cur, erased_only=False)


def _registered_pointers(entry: dict[str, Any]) -> set[str]:
    backend = entry.get("backend")
    if backend == "postgres":
        return _registered_postgres_pointers(entry)
    if backend not in ("local", "sqlite"):
        raise ValueError(f"unknown store backend {backend!r}")
    store = Path(str(entry["store"]))
    if not store.exists():
        parent = store.parent
        if parent.is_dir() and parent.stat().st_dev == entry.get("device", parent.stat().st_dev):
            raise _Deleted
        raise FileNotFoundError(f"{store} is not reachable")
    return sqlite_root_pointers(store) if backend == "sqlite" else json_store_pointers(store)


def other_store_cids(engine: Any, object_store: Any) -> tuple[set[str], list[str]]:
    """Payload cids other stores sharing ``object_store`` name (erased rows too), and the stores that could not be read.

    Other stores are the registered ones and, for a directory, the Local and SQLite stores beside it (stores
    written before the registry existed share ``<dir>/objects`` by default). A deleted registered file store
    leaves the registry; any other store that cannot be read is listed, never assumed to name nothing.
    """
    from mnemosyne.backup import _object_cid

    own = store_identity(engine)
    pointers: set[str] = set()
    unreadable: list[str] = []
    try:
        entries = object_store.registered_stores()
    except Exception:  # noqa: BLE001 - an unreadable registry might list any store
        entries = {}
        unreadable.append("the object store's store registry")
    for key, entry in sorted(entries.items()):
        if own is not None and _same_store(entry, own):
            continue  # the engine's own rows are read through the engine
        try:
            pointers |= _registered_pointers(entry)
        except _Deleted:
            with suppress(Exception):
                object_store.unregister_store(key)
        except Exception:  # noqa: BLE001 - one unreadable store must hold the sweep back, not end it
            unreadable.append(_label(entry))
    root = getattr(object_store, "root", None)
    if root is not None:
        neighbours = Path(root).parent
        read = {str(entry.get("store")) for entry in [*entries.values(), own or {}]}
        try:
            for path in sorted(neighbours.iterdir()) if neighbours.is_dir() else ():
                if str(path.resolve()) in read:
                    continue  # read above, or the engine's own
                if path.is_file() and path.suffix == ".json":
                    pointers |= json_store_pointers(path)
                elif path.is_dir():
                    pointers |= sqlite_root_pointers(path)
        except (OSError, ValueError, sqlite3.Error):
            unreadable.append(f"a store beside {root}")
    return {cid for pointer in pointers if (cid := _object_cid(pointer))}, unreadable


# -- discarding a branch ---------------------------------------------------------------------------------------


def _branch_only_pointers(engine: Any, branch: str, tenant_id: str | None) -> set[str]:
    """Payload pointers rows on ``branch`` hold that no live row on the tenant's main holds (those stay regardless).

    SQLite and Postgres branches copy the whole tenant, so they are read with one keyed query, not row by row.
    """
    kind = type(engine).__name__
    pointer_on_branch = ("SELECT DISTINCT content_pointer FROM evidence WHERE tenant_id = {p} AND branch = {p} "
                         "AND COALESCE(content_pointer, '') != '' AND content_pointer NOT IN (SELECT content_pointer "
                         "FROM evidence WHERE tenant_id = {p} AND branch = 'main' AND {live} "
                         "AND content_pointer IS NOT NULL)")
    if kind == "SqliteEngine" and tenant_id is not None:
        if tenant_id not in engine._all_tenant_ids():
            return set()  # never _connect an unknown tenant: that would create its file
        with engine._lock:
            rows = engine._connect(tenant_id).execute(pointer_on_branch.format(p="?", live="erased = 0"),
                                                      (tenant_id, branch, tenant_id)).fetchall()
        return {row[0] for row in rows}
    if kind == "PostgresEngine" and tenant_id is not None:
        from mnemosyne.ids import stable_uuid

        db_tenant_id = stable_uuid("tenant", tenant_id)
        with engine.connect() as conn, conn.cursor() as cur:
            engine._set_tenant(cur, db_tenant_id)
            cur.execute(pointer_on_branch.format(p="%s", live="erased = false"), (db_tenant_id, branch, db_tenant_id))
            return {row[0] for row in cur.fetchall()}
    evidence = getattr(engine, "evidence", {})
    if tenant_id is None:  # only the Local engine discards across tenants
        rows = [ev.to_dict() for ev in evidence.values() if ev.branch == branch]
    else:
        rows, after = [], ""
        while batch := engine.knowledge_source_batch(tenant_id, branch, collection="evidence", after=after, limit=512):
            after = batch[-1]["cid"]
            rows += batch
    kept = {ev.content_pointer for ev in evidence.values()
            if ev.branch == "main" and not ev.erased and (tenant_id is None or ev.tenant_id == tenant_id)}
    return {row["content_pointer"] for row in rows
            if row.get("content_pointer") and row.get("branch", "main") == branch} - kept


def shred_unneeded_payload(engine: Any, object_store: Any, pointer: str, tenant_id: str | None,
                           unneeded: list[str]) -> dict[str, Any]:
    """Shred an object payload unless a live row still needs it; an unneeded pointer joins ``unneeded``."""
    # Objects are keyed by plaintext sha256 alone, so another live row
    # (any tenant, branch or cid) may still need the same bytes.
    if engine.has_live_pointer_reference(pointer):
        return {"shredded": False, "reason": "shared_live_reference"}
    unneeded.append(pointer)
    try:
        return object_store.shred(pointer, tenant_id=tenant_id)
    except ValueError:  # a caller-supplied pointer this store does not own
        return {"shredded": False, "reason": "not_an_object_store_pointer"}


def _engine_discard(engine: Any, branch: str, tenant_id: str | None) -> None:
    try:
        engine.discard(branch, tenant_id=tenant_id)
    except TypeError:
        engine.discard(branch)


def discard_branch(engine: Any, branch: str, tenant_id: str | None = None,
                   object_store: Any = None) -> dict[str, Any]:
    """Discard the branch, then shred the payloads of its rows that no surviving row needs, here and in backups.

    Every branch discard goes through here (the discard tool, confirm's proposal branch, gate canaries): the
    engine deletes the rows outright, so after it nothing records which payloads they held. ``object_store``
    defaults to the one the engine was opened with; an engine without one has no payloads to shred.
    """
    from mnemosyne.backup import _engine_backups, _object_cid, scrub_discarded_objects

    object_store = object_store if object_store is not None else getattr(engine, "object_store", None)
    pointers = (_branch_only_pointers(engine, branch, tenant_id)
                if branch != "main" and object_store is not None else set())
    _engine_discard(engine, branch, tenant_id)
    # A discard is no erasure: bytes another store sharing the object store names stay, and while one of those
    # stores cannot be read none is shredded (the residue sweep takes what nobody names later).
    others, unreadable = (other_store_cids(engine, object_store)
                          if pointers and hasattr(object_store, "registered_stores") else (set(), []))
    unneeded: list[str] = []
    reports = [{"shredded": False, "reason": "unreadable_object_store"} if unreadable
               else {"shredded": False, "reason": "shared_with_another_store"} if _object_cid(pointer) in others
               else shred_unneeded_payload(engine, object_store, pointer, None, unneeded)
               for pointer in sorted(pointers)]
    report: dict[str, Any] = {"payloads": len(pointers), "shredded": sum(bool(r.get("shredded")) for r in reports)}
    if unreadable:
        report["unreadable_object_stores"] = unreadable
    if unneeded:
        report["backup_copies_removed"] = scrub_discarded_objects(engine, unneeded)
    if (found := _engine_backups(engine)) and found[3]:
        # Registered backups not reachable now: what they hold of this branch was neither counted nor removed.
        report["unreachable_backups"] = found[3]
    return report
