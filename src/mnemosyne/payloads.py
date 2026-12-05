"""Externalized payloads: which stores share an object store, and discarding a branch together with its payloads.

One object store can hold the payloads of several stores: a JSON store and a SQLite root side by side, a
Postgres engine run with the default --store, or one --object-store or bucket configured for many. Each store
records itself in the object store's registry (``.stores/``) when it opens it or writes a payload, so a sweep
run from one store keeps every payload another registered store names, and shreds nothing while a registered
store cannot be read. A Postgres store is recorded by the host, port, database, user, options and schema search
path its live connection reached, never by its password. Payloads an erasure or discard could not shred yet wait
in the object store's pending-shred list (``.pending-shred/``) until residue-cleanup can.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import suppress
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

# "service" names a pg_service.conf entry: without it a sweep would reach libpq's default database instead.
_PG_CONNECT = ("service", "host", "hostaddr", "port", "dbname", "user", "options")
_PG_FIELDS = (*_PG_CONNECT, "search_path")
# What a connection reached, checked against the record: another database or schema is not the recorded store.
_PG_REACHED = ("host", "port", "dbname", "search_path")
_NOT_THE_STORE = ("user", "device")  # how a store was reached, not which store it is


def _postgres_identity(dsn: str) -> dict[str, Any]:
    from psycopg.conninfo import conninfo_to_dict

    params = conninfo_to_dict(dsn)
    return {"backend": "postgres", **{key: str(params[key]) for key in _PG_CONNECT if params.get(key)}}


def postgres_connection_identity(conn: Any) -> dict[str, Any]:
    """The database a live connection reached, whatever PGHOST/PGPORT/PGDATABASE/PGSERVICE/PGOPTIONS said."""
    info = conn.info
    with conn.cursor() as cur:
        cur.execute("SELECT array_to_string(current_schemas(false), ',')")
        row = cur.fetchone()
    entry = {"backend": "postgres", "host": str(info.host), "port": str(info.port), "dbname": str(info.dbname),
             "user": str(info.user), "search_path": str(row[0] or "")}
    if info.options:
        entry["options"] = str(info.options)
    return entry


# libpq's environment fills whatever a DSN leaves out, so it is part of what a DSN reaches.
_LIBPQ_ENV = ("PGHOST", "PGHOSTADDR", "PGPORT", "PGDATABASE", "PGUSER", "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS",
              "PGSYSCONFDIR")
# One connection per process and DSN (stateless MCP mode opens an engine per tool call), not one per engine.
_REACHED: dict[tuple[str, ...], dict[str, Any]] = {}


def _engine_postgres_identity(dsn: str) -> dict[str, Any]:
    memo = (dsn, *(os.environ.get(name, "") for name in _LIBPQ_ENV))
    if memo not in _REACHED:
        try:
            import psycopg

            # Its own connection, not the engine's pool: a source transaction refuses any other statement.
            with psycopg.connect(dsn, connect_timeout=10) as conn:
                _REACHED[memo] = postgres_connection_identity(conn)
        except Exception:  # noqa: BLE001 - recorded as configured now, by the live connection next time
            logger.warning("could not read the Postgres connection's identity; recording the configured DSN's",
                           exc_info=True)
            return _postgres_identity(dsn)
    return dict(_REACHED[memo])


def store_identity(engine: Any) -> dict[str, Any] | None:
    """How another process finds this engine's store again; None for a store that lives only in memory."""
    dsn = getattr(engine, "dsn", None)
    if isinstance(dsn, str):
        return _engine_postgres_identity(dsn)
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
    register = getattr(object_store, "register_store", None)
    if register is not None and (entry := store_identity(engine)) is not None:
        register(entry)


def attach_object_store(engine: Any, object_store: Any) -> None:
    """Pair the engine with its object store and record the store there now.

    A bucket, or a Postgres store, is seen by no neighbour scan, so it is recorded at open, not at its first
    write: a store that wrote payloads before the registry existed is otherwise invisible to a sweep. A local
    directory that does not exist yet holds nothing of ours; its first write records the store.
    """
    with suppress(AttributeError):
        engine.object_store = object_store  # every branch discard (gate canaries, confirm) shreds through it
    root = getattr(object_store, "root", None)
    if root is None or Path(root).is_dir():
        try:
            register_store(engine, object_store)
        except Exception:  # noqa: BLE001 - a read-only directory, a bucket down now: the next write records it
            logger.warning("could not record this store in its object store's registry", exc_info=True)


# -- reading other stores --------------------------------------------------------------------------------------
# Each reader maps a payload pointer to whether a live (not erased) row names it.


class _Deleted(Exception):
    """A registered file store gone from a folder still on the device it was recorded on: its owner deleted it."""


def _name(found: dict[str, bool], pointer: Any, live: Any) -> None:
    if isinstance(pointer, str) and pointer:
        found[pointer] = found.get(pointer, False) or bool(live)


def json_store_pointers(path: Path) -> dict[str, bool]:
    data = json.loads(path.read_text(encoding="utf-8"))
    found: dict[str, bool] = {}
    if not (isinstance(data, dict) and isinstance(data.get("evidence"), list)):
        return found  # a JSON file that is not a store (runtime state, a key file)
    for row in data["evidence"]:
        if isinstance(row, dict):
            _name(found, row.get("content_pointer"), not row.get("erased"))
    return found


def sqlite_root_pointers(root: Path) -> dict[str, bool]:
    found: dict[str, bool] = {}
    for db in sorted(root.glob("*.db")):
        conn = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)  # live read: rows still in the WAL count
        try:
            for pointer, live in conn.execute(
                    "SELECT content_pointer, MAX(erased = 0) FROM evidence "
                    "WHERE COALESCE(content_pointer, '') != '' GROUP BY content_pointer"):
                _name(found, pointer, live)
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
        finally:
            conn.close()
    return found


def _each_tenant(cur: Any, query: str) -> Iterable[tuple[Any, ...]]:
    from mnemosyne.postgres_engine import PostgresEngine

    cur.execute("SELECT id FROM tenants")
    for (db_tenant_id,) in cur.fetchall():
        PostgresEngine._set_tenant(cur, db_tenant_id)  # row-level security shows one tenant at a time
        cur.execute(query, (db_tenant_id,))
        yield from cur.fetchall()


def postgres_pointers(cur: Any, *, erased_only: bool) -> set[str]:
    """Distinct evidence ``content_pointer`` values of every tenant (tombstoned rows only with ``erased_only``)."""
    return {row[0] for row in _each_tenant(cur, f"SELECT DISTINCT content_pointer FROM evidence WHERE tenant_id = %s "
                                                f"{'AND erased ' * erased_only}AND COALESCE(content_pointer, '') <> ''")}


def postgres_pointer_liveness(cur: Any) -> dict[str, bool]:
    found: dict[str, bool] = {}
    for pointer, live in _each_tenant(cur, "SELECT content_pointer, bool_or(NOT erased) FROM evidence "
                                           "WHERE tenant_id = %s AND COALESCE(content_pointer, '') <> '' "
                                           "GROUP BY content_pointer"):
        _name(found, pointer, live)
    return found


def _registered_postgres_pointers(entry: dict[str, Any], own: dict[str, Any] | None) -> dict[str, bool]:
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    # Every recorded field is passed, so PGHOST/PGPORT/PGDATABASE/PGOPTIONS of this process cannot redirect the
    # read. The registry holds no password: the configured DSN lends its own only when it names this very
    # database and user, else libpq's sources (PGPASSWORD, ~/.pgpass, a trusted socket) decide.
    params = {key: str(entry[key]) for key in _PG_CONNECT if entry.get(key)}
    if dsn := os.environ.get("MNEMOSYNE_POSTGRES_DSN"):
        configured = conninfo_to_dict(dsn)
        if configured.get("password") and all(str(configured.get(key) or "") == str(entry.get(key) or "")
                                              for key in ("host", "port", "dbname", "user")):
            params["password"] = str(configured["password"])
    with psycopg.connect(make_conninfo(**params), connect_timeout=10) as conn:
        conn.read_only = True
        reached = postgres_connection_identity(conn)
        if any(key in entry and str(entry[key]) != reached[key] for key in _PG_REACHED):
            raise ValueError("the recorded Postgres store's connection reached another database or schema")
        if own is not None and own.get("backend") == "postgres" and all(
                own.get(key) == reached[key] for key in _PG_REACHED):
            return {}  # this engine's own database (an older record of it): read through the engine
        with conn.cursor() as cur:
            return postgres_pointer_liveness(cur)


def _registered_pointers(entry: dict[str, Any], own: dict[str, Any] | None) -> dict[str, bool]:
    backend = entry.get("backend")
    if backend == "postgres":
        return _registered_postgres_pointers(entry, own)
    if backend not in ("local", "sqlite"):
        raise ValueError(f"unknown store backend {backend!r}")
    store = Path(str(entry["store"]))
    if not store.exists():
        parent = store.parent
        if parent.is_dir() and parent.stat().st_dev == entry.get("device", parent.stat().st_dev):
            raise _Deleted
        raise FileNotFoundError(f"{store} is not reachable")
    return sqlite_root_pointers(store) if backend == "sqlite" else json_store_pointers(store)


def other_store_references(engine: Any, object_store: Any) -> tuple[dict[str, dict[str, bool]], list[str]]:
    """By store label, the payload cids other stores sharing ``object_store`` name (and whether a live row does),
    and the stores that could not be read.

    Other stores are the registered ones and, for a directory, the Local and SQLite stores beside it (stores
    written before the registry existed share ``<dir>/objects`` by default). A deleted registered file store
    leaves the registry; any other store that cannot be read is listed, never assumed to name nothing.
    """
    from mnemosyne.backup import _object_cid

    own = store_identity(engine)
    named: dict[str, dict[str, bool]] = {}
    unreadable: list[str] = []

    def add(label: str, pointers: dict[str, bool]) -> None:
        cids = named.setdefault(label, {})
        for pointer, live in pointers.items():
            if cid := _object_cid(pointer):
                cids[cid] = cids.get(cid, False) or live

    try:
        entries = object_store.registered_stores()
    except Exception:  # noqa: BLE001 - an unreadable registry might list any store
        entries = {}
        unreadable.append("the object store's store registry")
    for key, entry in sorted(entries.items()):
        if own is not None and _same_store(entry, own):
            continue  # the engine's own rows are read through the engine
        try:
            add(_label(entry), _registered_pointers(entry, own))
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
                    add(str(path), json_store_pointers(path))
                elif path.is_dir():
                    add(str(path), sqlite_root_pointers(path))
        except (OSError, ValueError, sqlite3.Error):
            unreadable.append(f"a store beside {root}")
    return {label: cids for label, cids in named.items() if cids}, unreadable


def other_store_cids(engine: Any, object_store: Any) -> tuple[set[str], list[str]]:
    """Payload cids other stores sharing ``object_store`` name (erased rows too), and the stores that could not be read."""
    named, unreadable = other_store_references(engine, object_store)
    return {cid for cids in named.values() for cid in cids}, unreadable


def live_elsewhere(named: dict[str, dict[str, bool]]) -> dict[str, list[str]]:
    """Payload cid -> the other stores a live row of which names it."""
    found: dict[str, list[str]] = {}
    for label, cids in named.items():
        for cid, live in cids.items():
            if live:
                found.setdefault(cid, []).append(label)
    return found


# -- erasing and discarding payloads ---------------------------------------------------------------------------


def record_pending_shreds(object_store: Any, pointers: list[str], unreadable: list[str]) -> dict[str, Any]:
    """Put ``pointers`` on the object store's pending-shred list; the report says how many and why, never what."""
    report: dict[str, Any] = {"count": len(pointers)}
    if unreadable:
        report["unreadable_object_stores"] = unreadable
    try:
        object_store.record_pending_shreds(pointers)
    except Exception:  # noqa: BLE001 - reported, never silent: residue's erased/orphan passes still find them
        logger.warning("could not record %d payload(s) still to shred", len(pointers), exc_info=True)
        report["recorded"] = False
    return report


def _shred_or_pending(object_store: Any, pointer: str, tenant_id: str | None, pending: list[str]) -> dict[str, Any]:
    try:
        return object_store.shred(pointer, tenant_id=tenant_id)
    except ValueError:  # a caller-supplied pointer this store does not own
        return {"shredded": False, "reason": "not_an_object_store_pointer"}
    except Exception:  # noqa: BLE001 - an object store down now: residue-cleanup retries from the pending list
        logger.warning("could not shred a payload; it waits on the pending-shred list", exc_info=True)
        pending.append(pointer)
        return {"shredded": False, "reason": "pending_shred"}


def shred_erased_payloads(engine: Any, object_store: Any, pointers: Iterable[str], tenant_id: str | None,
                          unneeded: list[str]) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Shred erased payloads no live row needs, here or in another store sharing the object store.

    Content-addressed bytes another store holds live stay; the second value reports them under
    ``retained_shared_with_other_store`` (count and stores, no content). While another store cannot be read, or
    a shred fails, the payloads wait on the pending-shred list (``pending_shred``) for residue-cleanup.
    ``unneeded`` gets every payload no live row of this store needs: this store's backups lose them either way.
    """
    from mnemosyne.backup import _object_cid

    reports: dict[str, dict[str, Any]] = {}
    candidates = []
    for pointer in sorted(set(pointers)):
        if engine.has_live_pointer_reference(pointer):  # another tenant, branch or cid of this store
            reports[pointer] = {"shredded": False, "reason": "shared_live_reference"}
        else:
            candidates.append(pointer)
    unneeded.extend(candidates)
    named, unreadable = (other_store_references(engine, object_store)
                         if candidates and hasattr(object_store, "registered_stores") else ({}, []))
    holders = live_elsewhere(named)
    retained: set[str] = set()
    pending: list[str] = []
    for pointer in candidates:
        if stores := holders.get(_object_cid(pointer) or ""):
            retained.update(stores)
            reports[pointer] = {"shredded": False, "reason": "retained_shared_with_other_store"}
        elif unreadable:
            pending.append(pointer)
            reports[pointer] = {"shredded": False, "reason": "pending_shred"}
        else:
            reports[pointer] = _shred_or_pending(object_store, pointer, tenant_id, pending)
    extra: dict[str, Any] = {}
    if kept := sum(r.get("reason") == "retained_shared_with_other_store" for r in reports.values()):
        extra["retained_shared_with_other_store"] = {"count": kept, "stores": sorted(retained)}
    if pending:
        extra["pending_shred"] = record_pending_shreds(object_store, pending, unreadable)
    return reports, extra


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


def _engine_discard(engine: Any, branch: str, tenant_id: str | None) -> None:
    try:
        engine.discard(branch, tenant_id=tenant_id)
    except TypeError:
        engine.discard(branch)


def discard_branch(engine: Any, branch: str, tenant_id: str | None = None,
                   object_store: Any = None, *, always_discard: bool = False) -> dict[str, Any]:
    """Discard the branch, then shred the payloads of its rows that no surviving row needs, here and in backups.

    Every branch discard goes through here (the discard tool, confirm's proposal branch, gate canaries): the
    engine deletes the rows outright, so after it nothing records which payloads they held. ``object_store``
    defaults to the one the engine was opened with; an engine without one has no payloads to shred. A payload
    whose shred fails waits on the pending-shred list. With ``always_discard`` (the promotion gate) the branch is
    discarded even when its payloads cannot be listed, and nothing after the discard raises: it is logged.
    """
    object_store = object_store if object_store is not None else getattr(engine, "object_store", None)
    report: dict[str, Any] = {}
    try:
        pointers = (_branch_only_pointers(engine, branch, tenant_id)
                    if branch != "main" and object_store is not None else set())
    except Exception:
        if not always_discard:
            raise  # nothing changed yet: the caller may retry
        # The rows go now; their payloads, unnamed from here on, are left to residue-cleanup's orphan pass.
        logger.warning("could not list branch %r's payloads; discarding it without shredding", branch, exc_info=True)
        pointers, report["payload_query_failed"] = set(), True
    _engine_discard(engine, branch, tenant_id)
    try:
        report.update(_shred_discarded(engine, object_store, sorted(pointers)))
    except Exception:
        if not always_discard:
            raise
        logger.warning("discarded branch %r; shredding its payloads failed", branch, exc_info=True)
        if pointers:
            report["pending_shred"] = record_pending_shreds(object_store, sorted(pointers), [])
    return report


def _shred_discarded(engine: Any, object_store: Any, pointers: list[str]) -> dict[str, Any]:
    from mnemosyne.backup import _engine_backups, _object_cid, scrub_discarded_objects

    # A discard is no erasure: bytes another store sharing the object store names stay, and while one of those
    # stores cannot be read none is shredded: the ones this store no longer needs wait on the pending-shred list.
    others, unreadable = (other_store_cids(engine, object_store)
                          if pointers and hasattr(object_store, "registered_stores") else (set(), []))
    unneeded: list[str] = []
    pending: list[str] = []
    reports = []
    for pointer in pointers:
        if _object_cid(pointer) in others:
            reports.append({"shredded": False, "reason": "shared_with_another_store"})
        elif engine.has_live_pointer_reference(pointer):  # another tenant, branch or cid of this store
            reports.append({"shredded": False, "reason": "shared_live_reference"})
        elif unreadable:
            pending.append(pointer)
            reports.append({"shredded": False, "reason": "unreadable_object_store"})
        else:
            unneeded.append(pointer)
            reports.append(_shred_or_pending(object_store, pointer, None, pending))
    report: dict[str, Any] = {"payloads": len(pointers), "shredded": sum(bool(r.get("shredded")) for r in reports)}
    if unreadable:
        report["unreadable_object_stores"] = unreadable
    if pending:
        report["pending_shred"] = record_pending_shreds(object_store, pending, unreadable)
    if unneeded:
        report["backup_copies_removed"] = scrub_discarded_objects(engine, unneeded)
    if (found := _engine_backups(engine)) and found[3]:
        # Registered backups not reachable now: what they hold of this branch was neither counted nor removed.
        report["unreachable_backups"] = found[3]
    return report
